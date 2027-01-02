"""Periodic privacy-safe operational & aggregate user metrics for OpenTelemetry.

Only started on the PRIMARY worker when ``ANYLIST_OTEL_ENABLED=true``.
Exports strictly aggregate counts and host/health gauges (never user IDs,
usernames, emails, or raw IPs).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from sqlalchemy import func, select

from core.admin_health import build_health_snapshot
from core.instance_metrics import metrics as instance_metrics
from db import AsyncSessionLocal
from models.events import WatchEvent
from models.users import User

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 60

_STATUS_SCORE = {
    "healthy": 1.0,
    "degraded": 0.5,
    "unknown": 0.5,
    "critical": 0.0,
}


def status_score(status: str | None) -> float:
    return _STATUS_SCORE.get((status or "").lower(), 0.5)


class OperationalMetricsState:
    """In-memory snapshot of the latest health and aggregate user counts."""

    def __init__(self) -> None:
        self.health_status: float | None = None
        self.check_statuses: dict[str, float] = {}
        self.db_latency_ms: float | None = None
        self.sync_jobs: dict[str, int] = {}
        self.pipelines: dict[str, int] = {}
        self.db_worst_dead_ratio: float | None = None
        self.users_total: int | None = None
        self.users_new_24h: int | None = None
        self.users_active: dict[str, int] = {}

    async def refresh_once(self) -> None:
        try:
            async with AsyncSessionLocal() as db:
                snapshot = await build_health_snapshot(db, include_data=False)
                self._apply_health_snapshot(snapshot)
                await self._refresh_user_counts(db)
        except Exception:
            logger.exception("Failed to refresh operational OTel metrics snapshot")

    def _apply_health_snapshot(self, snapshot: dict[str, Any]) -> None:
        self.health_status = status_score(snapshot.get("status"))
        checks: dict[str, float] = {}
        for check in snapshot.get("checks") or ():
            name = str(check.get("name") or "")
            if not name:
                continue
            checks[name] = status_score(check.get("status"))
            details = check.get("details") or {}
            if name == "database" and isinstance(details.get("latency_ms"), (int, float)):
                self.db_latency_ms = float(details["latency_ms"])
            elif name == "sync_jobs":
                self.sync_jobs = {
                    "active": int(details.get("active") or 0),
                    "stale": int(details.get("stale") or 0),
                    "failed_24h": int(details.get("failed_last_24h") or 0),
                }
            elif name == "pipelines":
                self.pipelines = {
                    "total": int(details.get("total") or 0),
                    "failed": int(details.get("failed") or 0),
                    "degraded": int(details.get("degraded") or 0),
                }
            elif name == "database_maintenance" and isinstance(details.get("worst_dead_ratio"), (int, float)):
                self.db_worst_dead_ratio = float(details["worst_dead_ratio"])
        self.check_statuses = checks

    async def _refresh_user_counts(self, db: Any) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        total = int(await db.scalar(select(func.count()).select_from(User)) or 0)
        new_24h = int(
            await db.scalar(
                select(func.count()).select_from(User).where(User.created_at >= now - timedelta(hours=24))
            )
            or 0
        )
        active: dict[str, int] = {}
        for label, delta in (
            ("24h", timedelta(hours=24)),
            ("7d", timedelta(days=7)),
            ("30d", timedelta(days=30)),
        ):
            active[label] = int(
                await db.scalar(
                    select(func.count(func.distinct(WatchEvent.user_id))).where(
                        WatchEvent.created_at >= now - delta
                    )
                )
                or 0
            )
        self.users_total = total
        self.users_new_24h = new_24h
        self.users_active = active

    async def run(self, interval: int = POLL_INTERVAL_SECONDS) -> None:
        while True:
            await self.refresh_once()
            await asyncio.sleep(interval)


operational_state = OperationalMetricsState()


def register_operational_gauges(meter: Any, state: OperationalMetricsState = operational_state) -> None:
    """Attach OTel ObservableGauge callbacks backed by in-memory snapshots."""
    from opentelemetry.metrics import Observation

    def _host_cpu(_options: Any):
        latest = instance_metrics.latest
        if latest and latest.get("cpu") is not None:
            return [Observation(float(latest["cpu"]))]
        return []

    def _host_memory_pct(_options: Any):
        latest = instance_metrics.latest
        if latest and latest.get("memory") is not None:
            return [Observation(float(latest["memory"]))]
        return []

    def _host_memory_used(_options: Any):
        latest = instance_metrics.latest
        if latest and latest.get("memory_used") is not None:
            return [Observation(float(latest["memory_used"]))]
        return []

    def _host_memory_total(_options: Any):
        latest = instance_metrics.latest
        if latest and latest.get("memory_total") is not None:
            return [Observation(float(latest["memory_total"]))]
        return []

    def _process_rss(_options: Any):
        latest = instance_metrics.latest
        if latest and latest.get("rss") is not None:
            return [Observation(float(latest["rss"]))]
        return []

    def _process_uptime(_options: Any):
        latest = instance_metrics.latest
        if latest and latest.get("uptime") is not None:
            return [Observation(float(latest["uptime"]))]
        return []

    def _disk_used(_options: Any):
        latest = instance_metrics.latest
        if latest and latest.get("disk_used") is not None:
            return [Observation(float(latest["disk_used"]))]
        return []

    def _disk_total(_options: Any):
        latest = instance_metrics.latest
        if latest and latest.get("disk_total") is not None:
            return [Observation(float(latest["disk_total"]))]
        return []

    def _disk_ratio(_options: Any):
        latest = instance_metrics.latest
        if latest and latest.get("disk_used") is not None and latest.get("disk_total"):
            return [Observation(round(float(latest["disk_used"]) / float(latest["disk_total"]), 4))]
        return []

    def _health_overall(_options: Any):
        if state.health_status is not None:
            return [Observation(state.health_status)]
        return []

    def _health_checks(_options: Any):
        return [Observation(val, {"check": name}) for name, val in state.check_statuses.items()]

    def _db_latency(_options: Any):
        if state.db_latency_ms is not None:
            return [Observation(state.db_latency_ms)]
        return []

    def _sync_jobs(_options: Any):
        return [Observation(val, {"state": key}) for key, val in state.sync_jobs.items()]

    def _pipelines(_options: Any):
        return [Observation(val, {"state": key}) for key, val in state.pipelines.items()]

    def _db_dead_ratio(_options: Any):
        if state.db_worst_dead_ratio is not None:
            return [Observation(state.db_worst_dead_ratio)]
        return []

    def _users_total(_options: Any):
        if state.users_total is not None:
            return [Observation(state.users_total)]
        return []

    def _users_new_24h(_options: Any):
        if state.users_new_24h is not None:
            return [Observation(state.users_new_24h)]
        return []

    def _users_active(_options: Any):
        return [Observation(val, {"window": window}) for window, val in state.users_active.items()]

    meter.create_observable_gauge("anylist_host_cpu_percent", callbacks=[_host_cpu])
    meter.create_observable_gauge("anylist_host_memory_percent", callbacks=[_host_memory_pct])
    meter.create_observable_gauge("anylist_host_memory_used_bytes", callbacks=[_host_memory_used])
    meter.create_observable_gauge("anylist_host_memory_total_bytes", callbacks=[_host_memory_total])
    meter.create_observable_gauge("anylist_process_rss_bytes", callbacks=[_process_rss])
    meter.create_observable_gauge("anylist_process_uptime_seconds", callbacks=[_process_uptime])
    meter.create_observable_gauge("anylist_disk_used_bytes", callbacks=[_disk_used])
    meter.create_observable_gauge("anylist_disk_total_bytes", callbacks=[_disk_total])
    meter.create_observable_gauge("anylist_disk_used_ratio", callbacks=[_disk_ratio])
    meter.create_observable_gauge("anylist_health_status", callbacks=[_health_overall])
    meter.create_observable_gauge("anylist_health_check_status", callbacks=[_health_checks])
    meter.create_observable_gauge("anylist_db_latency_ms", callbacks=[_db_latency])
    meter.create_observable_gauge("anylist_sync_jobs", callbacks=[_sync_jobs])
    meter.create_observable_gauge("anylist_pipelines", callbacks=[_pipelines])
    meter.create_observable_gauge("anylist_db_worst_dead_ratio", callbacks=[_db_dead_ratio])
    meter.create_observable_gauge("anylist_users_total", callbacks=[_users_total])
    meter.create_observable_gauge("anylist_users_new_24h", callbacks=[_users_new_24h])
    meter.create_observable_gauge("anylist_users_active", callbacks=[_users_active])
