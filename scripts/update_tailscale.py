#!/usr/bin/env python3
"""Find and optionally apply the latest stable Tailscale client version."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.request import Request, urlopen


STABLE_INDEX_URL = "https://pkgs.tailscale.com/stable/"
VERSION_PATH = Path("tailscale-version.txt")
VERSION_RE = re.compile(r"tailscale_(\d+\.\d+\.\d+)_amd64\.tgz")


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


def current_version(version_file: Path = VERSION_PATH) -> str:
    value = version_file.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise RuntimeError(f"Invalid Tailscale version pin in {version_file}")
    return value


def update_version_file(version: str, version_file: Path = VERSION_PATH) -> bool:
    current = version_file.read_text(encoding="utf-8")
    updated = version + "\n"
    if current == updated:
        return False
    version_file.write_text(updated, encoding="utf-8", newline="")
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version-file", type=Path, default=VERSION_PATH)
    parser.add_argument("--index-url", default=STABLE_INDEX_URL)
    parser.add_argument("--check", action="store_true", help="Check the stable release without editing files")
    parser.add_argument("--apply", action="store_true", help="Update the workflow when a newer release exists")
    args = parser.parse_args()

    current = current_version(args.version_file)
    latest = stable_version(args.index_url)
    changed = False
    if args.apply and version_key(latest) > version_key(current):
        changed = update_version_file(latest, args.version_file)
    print(f"current={current} latest={latest} changed={str(changed).lower()}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"tailscale update check failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
