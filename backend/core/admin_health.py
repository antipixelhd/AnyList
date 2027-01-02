"""Bounded, read-only operator health snapshot.

This module deliberately reports local state only. It never contacts providers,
starts repair work, or reads credentials. The admin API uses the snapshot for a
human dashboard and agents can consume the same versioned JSON contract.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import shutil
import time
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from check_migrations import migration_heads
from core import data_health
from core.mirror.health import delivery_health
from core.pipelines import build_pipeline_snapshot
from core.config import settings
from models.sync import SyncJob, SyncStatus


SCHEMA_VERSION = 1
STALE_JOB_AFTER = timedelta(minutes=15)
FAILED_JOB_WINDOW = timedelta(hours=24)


def _check(name: str, status: str, *, summary: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    value: dict[str, Any] = {
        "name": name,
        "status": status,
        "summary": summary,
    }
    if details:
        value["details"] = details
    return value


def overall_status(checks: list[dict[str, Any]]) -> str:
    statuses = {check.get("status") for check in checks}
    if "critical" in statuses:
        return "critical"
    if "degraded" in statuses or "unknown" in statuses:
        return "degraded"
    return "healthy"


@lru_cache(maxsize=1)
def expected_migration_heads() -> tuple[str, ...]:
    """Return source migration heads once per process, without importing Alembic."""
    try:
        return tuple(migration_heads())
    except Exception:
        return ()


def _safe_revision() -> dict[str, str]:
    # APP_VERSION is embedded into release images. Avoid shelling out to git on
    # every dashboard refresh, and never expose arbitrary environment values.
    version = str(getattr(settings, "app_version", "dev") or "dev")
    if len(version) > 128:
        version = version[:128]
    source = "app_version" if version != "dev" else "unknown"
    return {"value": version, "source": source}


def _disk_check() -> dict[str, Any]:
    try:
        usage = shutil.disk_usage(settings.data_dir)
    except OSError as error:
        return _check("disk", "unknown", summary="Data-volume usage could not be read", details={"error": type(error).__name__})
    ratio = usage.used / usage.total if usage.total else 1.0
    status = "critical" if ratio >= 0.95 else "degraded" if ratio >= 0.90 else "healthy"
    return _check(
        "disk",
        status,
        summary="Data volume usage is within the operator threshold" if status == "healthy" else "Data volume is nearing capacity",
        details={
            "path": str(settings.data_dir),
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "used_ratio": round(ratio, 4),
        },
    )


async def _database_check(db: AsyncSession) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        await db.execute(text("SELECT 1"))
    except Exception as error:
        return _check("database", "critical", summary="Database query failed", details={"error": type(error).__name__})
    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    status = "degraded" if latency_ms >= 500 else "healthy"
    return _check("database", status, summary="Database is reachable" if status == "healthy" else "Database is reachable but slow", details={"latency_ms": latency_ms})


async def _migration_check(db: AsyncSession) -> dict[str, Any]:
    expected = set(expected_migration_heads())
    try:
        rows = await db.execute(text("SELECT version_num FROM alembic_version"))
        current = {str(row[0]) for row in rows}
    except Exception as error:
        return _check("migrations", "critical", summary="Migration state could not be read", details={"error": type(error).__name__})
    if not expected:
        return _check("migrations", "unknown", summary="Expected migration heads are unavailable", details={"current": sorted(current), "expected": []})
    status = "healthy" if current == expected else "critical"
    return _check(
        "migrations",
        status,
        summary="Database migrations are at the application heads" if status == "healthy" else "Database migrations do not match the application heads",
        details={"current": sorted(current), "expected": sorted(expected), "pending": sorted(expected - current), "unexpected": sorted(current - expected)},
    )


async def _sync_jobs_check(db: AsyncSession) -> dict[str, Any]:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff = now - FAILED_JOB_WINDOW
    stale_cutoff = now - STALE_JOB_AFTER
    try:
        active = int(await db.scalar(select(func.count()).select_from(SyncJob).where(SyncJob.status.in_((SyncStatus.pending, SyncStatus.running)))) or 0)
        stale = int(await db.scalar(select(func.count()).select_from(SyncJob).where(SyncJob.status.in_((SyncStatus.pending, SyncStatus.running)), SyncJob.updated_at < stale_cutoff)) or 0)
        later = aliased(SyncJob)
        recovered = select(later.id).where(
            later.user_id == SyncJob.user_id,
            later.source == SyncJob.source,
            later.connection_id.is_not_distinct_from(SyncJob.connection_id),
            later.job_type == SyncJob.job_type,
            later.status == SyncStatus.completed,
            later.errors == 0,
            later.created_at > SyncJob.updated_at,
        ).exists()
        failed, unresolved = (await db.execute(
            select(func.count(), func.count().filter(~recovered)).select_from(SyncJob).where(
                SyncJob.status == SyncStatus.failed, SyncJob.updated_at >= cutoff)
        )).one()
    except Exception as error:
        return _check("sync_jobs", "unknown", summary="Sync-job state could not be read", details={"error": type(error).__name__})
    status = "critical" if stale else "degraded" if unresolved else "healthy"
    summary = "No stale or unresolved sync jobs" if status == "healthy" else "Sync jobs need operator attention"
    return _check("sync_jobs", status, summary=summary, details={
        "active": active, "stale": stale, "failed_last_24h": failed, "unresolved_last_24h": unresolved})


async def data_health_check(db: AsyncSession) -> dict[str, Any]:
    try:
        report = await data_health.report(db)
        warnings = sum(int(item.get("count") or 0) for item in report.get("checks", []) if item.get("severity") == "warning")
        infos = sum(int(item.get("count") or 0) for item in report.get("checks", []) if item.get("severity") == "info")
        return _check("data_health", "degraded" if warnings else "healthy", summary="No data-health warnings" if not warnings else "Data-health findings need review", details={"warning_findings": warnings, "info_findings": infos, "tracked_titles": report.get("tracked_titles"), "catalogue_records": report.get("catalogue_records"), "checked_at": report.get("checked_at")})
    except Exception as error:
        return _check("data_health", "unknown", summary="Data-health report could not be generated", details={"error": type(error).__name__})


async def build_health_snapshot(db: AsyncSession, request: Any | None = None, *, include_data: bool = True) -> dict[str, Any]:
    """Build a small, deterministic, provider-free health report."""
    checks: list[dict[str, Any]] = []
    checks.append(await _database_check(db))
    checks.append(await _migration_check(db))

    if include_data:
        checks.append(await data_health_check(db))

    try:
        from core import ram_warmer, read_model_ram
        from core.ram_budget import budget_manager
        from core.rebuild_coalescer import coalescer
        ram = budget_manager.snapshot()
        listener = read_model_ram.listener_status()
        runtime_status = "healthy"
        if ram.get("recent_warnings") or ram.get("utilization_ratio", 0) >= 1:
            runtime_status = "degraded"
        if ram.get("configured_budget_mb", 0) > 0 and not listener.get("connected"):
            runtime_status = "degraded"
        checks.append(_check("runtime", runtime_status, summary="Runtime caches and workers are operating" if runtime_status == "healthy" else "Runtime cache or listener state needs review", details={"ram_budget": ram, "ram_warmer": ram_warmer.status(), "read_model_listener": listener, "rebuild_coalescer": coalescer.stats()}))
    except Exception as error:
        checks.append(_check("runtime", "unknown", summary="Runtime diagnostics could not be read", details={"error": type(error).__name__}))

    checks.append(await _sync_jobs_check(db))
    if mirror := await delivery_health(db):
        checks.append(mirror)
    configured = bool((settings.steamgriddb_api_key or '').strip())
    checks.append(_check(
        "providers",
        "healthy" if configured else "degraded",
        summary="SteamGridDB credentials are configured" if configured else "SteamGridDB credentials are not configured",
        details={"steamgriddb_configured": configured},
    ))
    try:
        pipelines = await build_pipeline_snapshot(db)
        summary = pipelines["summary"]
        pipeline_status = "critical" if summary["failed"] else "degraded" if summary["degraded"] else "healthy"
        checks.append(_check(
            "pipelines",
            pipeline_status,
            summary="Automatic jobs are operating" if pipeline_status == "healthy" else "Automatic jobs need operator attention",
            details={"total": summary["total"], "failed": summary["failed"], "degraded": summary["degraded"]},
        ))
        maintenance = summary["database_maintenance"]
        checks.append(_check(
            "database_maintenance",
            maintenance.get("status", "unknown"),
            summary="Autovacuum and autoanalyze are within the bloat threshold" if maintenance.get("status") == "healthy" else "Database maintenance needs review",
            details={"worst_dead_ratio": maintenance.get("worst_dead_ratio", 0), "tables": maintenance.get("tables", [])[:5]},
        ))
    except Exception as error:
        checks.append(_check("pipelines", "unknown", summary="Automatic job diagnostics could not be generated", details={"error": type(error).__name__}))
    checks.append(_disk_check())
    revision = _safe_revision()
    checks.append(_check("deployment", "healthy" if revision["source"] != "unknown" else "unknown", summary="Application revision is identified" if revision["source"] != "unknown" else "Application revision is not identified", details={"revision": revision["value"], "source": revision["source"]}))

    return {
        "schema_version": SCHEMA_VERSION,
        "status": overall_status(checks),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
        "runtime": {"app_version": revision["value"], "data_dir": str(settings.data_dir)},
    }
