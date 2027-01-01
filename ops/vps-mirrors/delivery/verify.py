"""Read-only delivery checks. Report labels only, never provider data or unit environments."""
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

BASE = Path("/opt/anylist-delivery")
RECEIVER = Path("/opt/anylist-receipts")
SYSTEM = Path("/etc/systemd/system")
SOURCES = ("tmdb.films", "igdb.bundles", "igdb.admissions", "igdb.media", "igdb.editions", "tmdb.titles", "tvdb.titles")
STREAMS = ("films", "bundles", "admissions", "gallery", "steam", "editions", "index", "tmdb", "tvdb")


def check():
    failures = []
    def require(ok, label):
        if not ok:
            failures.append(label)
    def service(name, expected):
        value = subprocess.check_output(["systemctl", "show", "-p", expected[0],
                                         "--value", name], text=True, timeout=5).strip()
        require(value == expected[1], name)
    for release, sub in ((BASE, "backend"), (RECEIVER, "receiver")):
        result = subprocess.run(["sha256sum", "--quiet", "-c", "../SHA256SUMS"],
                                cwd=release / "current" / sub, capture_output=True, timeout=15, check=False)
        require(not result.returncode, release.name)
    files = json.loads((BASE / "installed.json").read_text())
    for path, digest in files.items():
        p = Path(path)
        require(p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest() == digest, p.name)
    managed = Path("/opt/public-gateway/Caddyfile").read_text().split("# BEGIN ANYLIST PUBLIC BETA\n")
    require(len(managed) == 2, "beta-gateway")
    if len(managed) == 2:
        block = managed[1].split("# END ANYLIST PUBLIC BETA")[0]
        require('X-AnyList-Public-Beta "ON"' in block and "unix//config/anylist-igdb.sock" in block,
                "igdb-route")
    service("anylist-receipt-audit.service", ("Result", "success"))
    service("anylist-igdb-inbox.socket", ("ActiveState", "active"))
    service("anylist-igdb-impact.timer", ("ActiveState", "active"))
    service("anylist-igdb-impact.service", ("Result", "success"))
    service("anylist-igdb-health.timer", ("ActiveState", "active"))
    service("anylist-igdb-inbox.service", ("ActiveState", "active"))
    service("anylist-igdb-admission.timer", ("UnitFileState", "disabled"))
    service("anylist-igdb-admission.timer", ("ActiveState", "inactive"))
    service("anylist-igdb-media.timer", ("ActiveState", "active"))
    service("anylist-igdb-local.timer", ("ActiveState", "active"))
    for unit in ["anylist-feed@" + x for x in SOURCES] + ["anylist-import-beta@" + x for x in STREAMS]:
        service(unit + ".timer", ("ActiveState", "active"))
        service(unit + ".service", ("Result", "success"))
    for collector in ("tvdb-capture", "tvdb-refresh", "tvdb-local", "tmdb-refresh", "tmdb-detail-follower"):
        service("anylist-mirror-" + collector + ".timer", ("ActiveState", "active"))
        service("anylist-mirror-" + collector + ".service", ("Result", "success"))
    for unit in ("anylist-igdb-health", "anylist-igdb-media", "anylist-mirror-imdb-generation",
                 "anylist-mirror-tvmaze-pilot"):
        service(unit + ".service", ("Result", "success"))
    return failures


def report():
    metrics = {}
    try:
        problems = check()
        source = Path("/var/lib/anylist-receipt-audit/status.json")
        if source.stat().st_size > 2048:
            raise ValueError("Invalid queue report")
        raw = json.loads(source.read_text())
        for key in ("checked", "quiet_seconds", "work", "work_age", "source_change",
                    "source_change_age", "impact", "impact_stalled", "impact_holds", "impact_timeouts"):
            if type(raw[key]) is not int or raw[key] < 0:
                raise ValueError("Invalid queue counter")
            metrics[key] = raw[key]
        if raw["restored"] is not False or not -60 <= time.time() - metrics["checked"] <= 300:
            problems.append("receipt-watermark")
        if max(metrics["work_age"], metrics["source_change_age"], metrics["impact_stalled"]) > 1800:
            problems.append("receipt-backlog")
        if metrics["impact_timeouts"]:
            problems.append("repeated-impact-timeout")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        problems = [type(exc).__name__]
    status = Path("/var/lib/anylist-delivery-audit/status.json")
    tmp = status.with_suffix(".tmp")
    tmp.write_text(json.dumps({"checked": int(time.time()), "failures": problems, "receipts": metrics}))
    tmp.replace(status)
    print("delivery audit", problems or "ok")
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(report())
