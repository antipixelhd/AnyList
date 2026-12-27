#!/usr/bin/env python3
"""Find and optionally apply the latest stable Tailscale client version."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.request import Request, urlopen


STABLE_INDEX_URL = "https://pkgs.tailscale.com/stable/"
WORKFLOW_PATH = Path(".github/workflows/preview-remote.yml")
VERSION_RE = re.compile(r"tailscale_(\d+\.\d+\.\d+)_amd64\.tgz")
WORKFLOW_VERSION_RE = re.compile(r"^(\s+version:\s*)(\d+\.\d+\.\d+)(\s*)$", re.MULTILINE)


def stable_version(index_url: str = STABLE_INDEX_URL) -> str:
    request = Request(index_url, headers={"User-Agent": "AnyList-Tailscale-Updater/1"})
    with urlopen(request, timeout=20) as response:
        document = response.read().decode("utf-8", errors="replace")
    versions = sorted({match.group(1) for match in VERSION_RE.finditer(document)}, key=version_key)
    if not versions:
        raise RuntimeError(f"No stable amd64 Tailscale archive found at {index_url}")
    return versions[-1]


def version_key(version: str) -> tuple[int, int, int]:
    return tuple(int(part) for part in version.split("."))


def current_version(workflow: Path = WORKFLOW_PATH) -> str:
    text = workflow.read_text(encoding="utf-8")
    matches = WORKFLOW_VERSION_RE.findall(text)
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly one pinned Tailscale version in {workflow}")
    return matches[0][1]


def update_workflow(version: str, workflow: Path = WORKFLOW_PATH) -> bool:
    text = workflow.read_text(encoding="utf-8")
    updated, count = WORKFLOW_VERSION_RE.subn(rf"\g<1>{version}\g<3>", text, count=1)
    if count != 1:
        raise RuntimeError(f"Expected exactly one pinned Tailscale version in {workflow}")
    if updated == text:
        return False
    workflow.write_text(updated, encoding="utf-8", newline="")
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workflow", type=Path, default=WORKFLOW_PATH)
    parser.add_argument("--index-url", default=STABLE_INDEX_URL)
    parser.add_argument("--check", action="store_true", help="Check the stable release without editing files")
    parser.add_argument("--apply", action="store_true", help="Update the workflow when a newer release exists")
    args = parser.parse_args()

    current = current_version(args.workflow)
    latest = stable_version(args.index_url)
    changed = False
    if args.apply and version_key(latest) > version_key(current):
        changed = update_workflow(latest, args.workflow)
    print(f"current={current} latest={latest} changed={str(changed).lower()}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"tailscale update check failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
