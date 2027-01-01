"""Refresh least-privilege ACLs when the receiver reopens its SQLite WAL."""
from pathlib import Path
import subprocess
import time

root = Path("/var/lib/anylist-igdb-inbox")
files = [root / ("receipts.db" + suffix) for suffix in ("", "-wal", "-shm")]
for _ in range(100):
    if all(p.is_file() and not p.is_symlink() for p in files):
        subprocess.run(["/usr/bin/setfacl", "-m", "u:anylist-feed:r--", *files], check=True)
        break
    time.sleep(.1)
else:
    raise RuntimeError("Missing SQLite receipt sidecars")
