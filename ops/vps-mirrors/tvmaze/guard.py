"""Refuse unattended reservations if the known TVmaze paths change."""
from pathlib import Path
import hashlib
import subprocess
import sys
sys.path.insert(0, "/opt/anylist-mirror-common")
from production_container import resolve_production_container

ROOT = Path(__file__).resolve().parent
FILES = ["core/catalogue_providers.py", "core/character_backfill.py", "core/data_health_repairs.py", "core/scheduler.py"]


def inventory():
    hashes = []
    for env in ("beta", "development-1", "development-2", "main"):
        base = Path("/srv/anylist-preview") / env / "checkout/backend"
        files = FILES + (["core/game_work.py"] if env in ("beta", "development-1", "main") else [])
        if env == "main":
            cmd = ["docker", "exec", "-w", "/app/backend", resolve_production_container()]
            cwd = None
        else:
            cmd = []
            cwd = base
        def read(args):
            return subprocess.check_output(cmd + args, cwd=cwd, timeout=8)
        hashes.append(read(["sha256sum", *files]))
        hits = sorted(read(["grep", "-rl", "--include=*.py", "api.tvmaze.com", "core", "routers"]).splitlines())
        if hits != [b"core/catalogue_providers.py", b"core/character_backfill.py"]:
            raise RuntimeError("TVmaze caller inventory changed")
    return hashlib.sha256(b"".join(hashes)).hexdigest()


def verify():
    if inventory() != (ROOT / "callers.sha256").read_text().strip():
        raise RuntimeError("TVmaze deployment changed; re-audit before resuming")


if __name__ == "__main__":
    print(inventory())
