"""Bounded, read-only diagnostics for automatic jobs and database maintenance.

This module intentionally derives state from existing sync rows and PostgreSQL
statistics. It does not write telemetry from scheduler loops or contact any
provider.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from models.sync import SyncStatus


SCHEMA_VERSION = 1
MAX_JOBS = 100
MAX_MIRRORS = 32
MAX_SNAPSHOT_BYTES = 128 * 1024
# PostgreSQL's default autovacuum_vacuum_scale_factor (0.20) does not trigger
# until dead tuples exceed 20% of live tuples (~16.7% dead ratio) plus a
# 1-minute naptime. Keep small/active tables visible, and alert only when a
# material backlog exceeds normal autovacuum headroom.
MIN_DEAD_TUPLES = 10_000
DEGRADED_DEAD_RATIO = 0.30
CRITICAL_DEAD_RATIO = 0.50
FAILED_SYNC_WINDOW = timedelta(hours=24)
_MIRROR_TIMER_RE = re.compile(r"^(anylist-mirror-[a-z0-9-]+)\.timer\s+", re.IGNORECASE)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _sync_status(value: SyncStatus | str | None) -> str:
    value = getattr(value, "value", value)
    return {
        "completed": "healthy",
        "failed": "failed",
        "running": "degraded",
        "pending": "deferred",
        "cancelled": "idle",
    }.get(str(value), "unknown")


def _duration_ms(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None:
        return None
    return max(0, round((end - start).total_seconds() * 1000))


def _job(name: str, description: str, schedule: str, *, status: str = "idle",
         last_run_at: str | None = None, duration_ms: int | None = None,
         category: str = "automatic", details: dict[str, Any] | None = None) -> dict[str, Any]:
    value: dict[str, Any] = {
        "id": name,
        "name": name.replace("_", " ").title(),
        "description": description,
        "schedule": schedule,
        "last_run_at": last_run_at,
        "status": status,
        "last_duration_ms": duration_ms,
        "category": category,
    }
    if details:
        value["details"] = details
    return value


def _mirror_status_snapshot() -> dict[str, dict[str, Any]]:
    raw_path = os.getenv("ANYLIST_VPS_MIRROR_STATUS_FILE")
    if not raw_path:
        return {}
    try:
        path = Path(raw_path)
        if path.stat().st_size > MAX_SNAPSHOT_BYTES:
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
        rows = payload.get("jobs", payload) if isinstance(payload, dict) else payload
        if not isinstance(rows, dict):
            return {}
        return {str(key): value for key, value in list(rows.items())[:MAX_MIRRORS] if isinstance(value, dict)}
    except (OSError, ValueError, TypeError):
        return {}


def _mirror_names() -> list[str]:
    inventory = Path(__file__).resolve().parents[2] / "ops" / "vps-mirrors" / "inventory.txt"
    try:
        lines = inventory.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    in_timers = False
    names: list[str] = []
    for line in lines:
        if line.strip() == "[mirror-timers]":
            in_timers = True
            continue
        if in_timers and line.startswith("["):
            break
        if in_timers:
            match = _MIRROR_TIMER_RE.match(line.strip())
            if match:
                names.append(match.group(1))
    return names[:MAX_MIRRORS]


async def _sync_jobs(db: AsyncSession) -> list[dict[str, Any]]:
    try:
        rows = list((await db.execute(
            text("""
                SELECT job_type, status, created_at, updated_at, error_message,
                       COUNT(*) OVER (PARTITION BY job_type) AS job_count
                FROM sync_jobs
                ORDER BY updated_at DESC
                LIMIT :limit
            """), {"limit": MAX_JOBS}
        )).mappings())
    except Exception:
        return []
    latest: dict[str, Any] = {}
    for row in rows:
        job_type = str(row["job_type"] or "sync")
        latest.setdefault(job_type, row)
    now = datetime.now(timezone.utc)
    result: list[dict[str, Any]] = []
    for job_type, row in latest.items():
        status = _sync_status(row["status"])
        updated_at = row["updated_at"]
        if status == "failed" and isinstance(updated_at, datetime):
            ts = updated_at if updated_at.tzinfo is not None else updated_at.replace(tzinfo=timezone.utc)
            if now - ts > FAILED_SYNC_WINDOW:
                status = "idle"
        result.append(_job(
            f"sync:{job_type}",
            f"Latest {job_type.replace('_', ' ')} job across configured accounts",
            "Per-account interval, checked every 5 minutes",
            status=status,
            last_run_at=_iso(row["updated_at"]),
            duration_ms=_duration_ms(row["created_at"], row["updated_at"]),
            category="sync",
            details={"job_type": job_type, "job_count": int(row["job_count"] or 0), "error": row["error_message"]},
        ))
    return result


async def _database_maintenance(db: AsyncSession) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        rows = list((await db.execute(text("""
            SELECT relname AS table_name, n_live_tup, n_dead_tup,
                   last_autovacuum, last_autoanalyze
            FROM pg_stat_user_tables
            ORDER BY CASE WHEN n_dead_tup >= :minimum
                          THEN n_dead_tup::numeric / greatest(n_live_tup + n_dead_tup, 1)
                          ELSE 0 END DESC, n_dead_tup DESC, relname
            LIMIT 12
        """), {"minimum": MIN_DEAD_TUPLES})).mappings())
    except Exception as error:
        return _job("database_maintenance", "PostgreSQL autovacuum and autoanalyze health", "Managed by PostgreSQL", status="unknown", category="database", details={"error": type(error).__name__}), {"status": "unknown", "tables": []}
    tables = []
    worst = 0.0
    for row in rows:
        live = int(row["n_live_tup"] or 0)
        dead = int(row["n_dead_tup"] or 0)
        ratio = dead / max(1, live + dead)
        if dead >= MIN_DEAD_TUPLES:
            worst = max(worst, ratio)
        tables.append({"table": row["table_name"], "live_tuples": live, "dead_tuples": dead, "dead_ratio": round(ratio, 4), "last_autovacuum": _iso(row["last_autovacuum"]), "last_autoanalyze": _iso(row["last_autoanalyze"])})
    # Compare before rounding so a near-threshold estimate cannot trigger an early alert.
    status = "critical" if worst >= CRITICAL_DEAD_RATIO else "degraded" if worst >= DEGRADED_DEAD_RATIO else "healthy"
    details = {"tables": tables, "worst_dead_ratio": round(worst, 4), "minimum_dead_tuples": MIN_DEAD_TUPLES}
    item = _job("database_maintenance", "PostgreSQL autovacuum and autoanalyze health", "Managed by PostgreSQL", status=status, category="database", details=details)
    return item, {"status": status, **details}


async def build_pipeline_snapshot(db: AsyncSession) -> dict[str, Any]:
    jobs = await _sync_jobs(db)
    jobs.extend([
        _job("ingestions", "Automatic imports and enrichment queues", "Retry queues and scheduled workers", category="ingestion"),
        _job("live_feeds", "Live feed and delivery retry workers", "Every 60 seconds while the primary worker is running", category="live_feed"),
    ])
    mirror_snapshot = _mirror_status_snapshot()
    mirror_names = _mirror_names()
    if not mirror_names:
        jobs.append(_job("vps_mirrors", "External VPS mirror timers", "Installed systemd timers", status="unknown", category="vps_mirror", details={"available": False}))
    for name in mirror_names:
        state = mirror_snapshot.get(name, {})
        raw_status = str(state.get("status", "unknown"))
        status = raw_status if raw_status in {"healthy", "degraded", "failed", "deferred", "idle", "unknown"} else "unknown"
        duration = state.get("last_duration_ms")
        duration = int(duration) if isinstance(duration, (int, float)) and duration >= 0 else None
        last_run = state.get("last_run_at")
        last_run = str(last_run)[:128] if isinstance(last_run, str) else None
        jobs.append(_job(name, "External VPS mirror timer", "See installed systemd timer cadence", status=status, last_run_at=last_run, duration_ms=duration, category="vps_mirror"))
    database_job, maintenance = await _database_maintenance(db)
    jobs.append(database_job)
    # database_maintenance is reported as its own top-level health check;
    # keep it visible in jobs without double-counting it in pipelines status.
    pipeline_jobs = [item for item in jobs if item["id"] != "database_maintenance"]
    return {
        "schema_version": SCHEMA_VERSION,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "jobs": jobs[:MAX_JOBS],
        "summary": {
            "total": len(jobs[:MAX_JOBS]),
            "failed": sum(item["status"] == "failed" for item in pipeline_jobs),
            "degraded": sum(item["status"] in {"degraded", "critical"} for item in pipeline_jobs),
            "database_maintenance": maintenance,
        },
    }
