"""Shared CPU, foreground-concurrency, and DB-headroom gate for background work.

Protects interactive user traffic (1,000+ concurrent readers on warm pages)
from background read-model rebuilds, RAM warming, and provider-impact fan-out:

- ``HIGH`` headroom (off-peak): full batch sizes, proactive rebuilds, and
  relation fan-out.
- ``MODERATE`` load (active users): fast-lane metadata & admissions continue,
  proactive rebuilds shrink to hot-only with longer debounce, and heavy
  relation fan-out defers to SWR / off-peak passes.
- ``CONSTRAINED`` load (CPU/traffic/DB spike): pause all non-critical
  background rebuilds and warming. Privacy/removal purges (``critical``)
  always run immediately.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from enum import Enum
import json
import os
from pathlib import Path
import time
from typing import Any

from sqlalchemy import text

_HEARTBEAT_MAX_AGE_S = 10.0


def default_heartbeat_path() -> Path | None:
    raw = os.environ.get("ANYLIST_HEADROOM_FILE")
    if raw:
        return Path(raw)
    if os.name == "posix":
        run_dir = Path("/run/anylist")
        if run_dir.exists() and os.access(run_dir, os.W_OK):
            return run_dir / "headroom.json"
        return Path("/tmp/anylist-headroom.json")
    return None


class HeadroomMode(str, Enum):
    HIGH = "high"
    MODERATE = "moderate"
    CONSTRAINED = "constrained"


@dataclass(frozen=True)
class HeadroomSnapshot:
    mode: HeadroomMode
    inflight_requests: int
    peak_inflight_requests: int
    cpu_utilization: float | None
    load_per_cpu: float | None
    pg_active_queries: int | None
    sampled_at: float

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["mode"] = self.mode.value
        return data


class HeadroomGate:
    """Lightweight, cached resource-headroom evaluator shared across workers."""

    def __init__(
        self,
        *,
        sample_ttl_s: float = 1.0,
        moderate_inflight: int = 6,
        high_inflight: int = 24,
        moderate_cpu: float = 0.55,
        high_cpu: float = 0.80,
        moderate_load_per_cpu: float = 0.85,
        high_load_per_cpu: float = 1.25,
        moderate_pg_active: int = 5,
        high_pg_active: int = 12,
    ) -> None:
        self._sample_ttl_s = max(0.05, float(sample_ttl_s))
        self._moderate_inflight = moderate_inflight
        self._high_inflight = high_inflight
        self._moderate_cpu = moderate_cpu
        self._high_cpu = high_cpu
        self._moderate_load_per_cpu = moderate_load_per_cpu
        self._high_load_per_cpu = high_load_per_cpu
        self._moderate_pg_active = moderate_pg_active
        self._high_pg_active = high_pg_active

        self._inflight = 0
        self._peak_inflight = 0
        self._pg_active: int | None = None
        self._pg_sampled_at: float = 0.0
        self._prev_proc_stat: tuple[int, int] | None = None
        self._last_cpu_util: float | None = None
        self._last_load_per_cpu: float | None = None
        self._last_external_inflight: int = 0
        self._last_sys_sample_at: float = 0.0
        self._heartbeat_path: Path | None = default_heartbeat_path()
        self._override_mode: HeadroomMode | None = None
        self._stats = {
            "deferred_rebuilds": 0,
            "deferred_relations": 0,
            "deferred_warmer": 0,
            "deferred_mirror_imports": 0,
        }

    def begin_request(self) -> None:
        self._inflight += 1
        if self._inflight > self._peak_inflight:
            self._peak_inflight = self._inflight

    def end_request(self) -> None:
        if self._inflight > 0:
            self._inflight -= 1

    def set_override(self, mode: HeadroomMode | str | None) -> None:
        if mode is None:
            self._override_mode = None
        elif isinstance(mode, HeadroomMode):
            self._override_mode = mode
        else:
            self._override_mode = HeadroomMode(str(mode).lower())

    def record_pg_active(self, active_queries: int | None) -> None:
        self._pg_active = None if active_queries is None else max(0, int(active_queries))
        self._pg_sampled_at = time.monotonic()

    async def sample_pg_active(self, db: Any) -> int | None:
        """Cheaply sample active non-idle Postgres queries (cached for sample_ttl_s)."""
        now = time.monotonic()
        if self._pg_active is not None and (now - self._pg_sampled_at) < self._sample_ttl_s:
            return self._pg_active
        try:
            active = await db.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND state = 'active' AND pid <> pg_backend_pid()"
                )
            )
            self.record_pg_active(int(active or 0))
            return self._pg_active
        except Exception:
            return self._pg_active

    def _read_linux_cpu_util(self) -> float | None:
        try:
            with open("/proc/stat", "r", encoding="ascii") as fh:
                first = fh.readline()
            if not first.startswith("cpu "):
                return None
            parts = [int(x) for x in first.split()[1:9]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            total = sum(parts)
            prev = self._prev_proc_stat
            self._prev_proc_stat = (idle, total)
            if prev is None:
                return None
            d_total = total - prev[1]
            d_idle = idle - prev[0]
            if d_total <= 0:
                return self._last_cpu_util
            return max(0.0, min(1.0, 1.0 - (d_idle / d_total)))
        except OSError:
            return None

    def _read_load_per_cpu(self) -> float | None:
        if not hasattr(os, "getloadavg"):
            return None
        try:
            load1, _, _ = os.getloadavg()
            cpus = max(1, os.cpu_count() or 1)
            return round(load1 / cpus, 3)
        except OSError:
            return None

    def _read_external_inflight(self) -> int:
        path = self._heartbeat_path
        if path is None:
            return 0
        try:
            raw = path.read_text(encoding="ascii")
            data = json.loads(raw)
            ts = float(data.get("ts", 0.0))
            if (time.time() - ts) > _HEARTBEAT_MAX_AGE_S:
                return 0
            return max(0, int(data.get("inflight", 0)))
        except (OSError, ValueError, TypeError):
            return 0

    def write_heartbeat(self, path: Path | None = None) -> bool:
        """Atomically publish API foreground concurrency for external systemd workers."""
        target = self._heartbeat_path if path is None else path
        if target is None:
            return False
        try:
            if not target.parent.exists():
                return False
            payload = json.dumps({"ts": round(time.time(), 2), "inflight": self._inflight, "pid": os.getpid()})
            tmp = target.with_suffix(".tmp")
            tmp.write_text(payload, encoding="ascii")
            tmp.replace(target)
            return True
        except OSError:
            return False

    async def heartbeat_loop(self, interval_s: float = 2.0) -> None:
        while True:
            self.write_heartbeat()
            await asyncio.sleep(max(0.5, float(interval_s)))

    def _refresh_system_metrics(self, now: float) -> None:
        if (now - self._last_sys_sample_at) < self._sample_ttl_s:
            return
        self._last_sys_sample_at = now
        cpu = self._read_linux_cpu_util()
        if cpu is not None:
            self._last_cpu_util = round(cpu, 3)
        self._last_load_per_cpu = self._read_load_per_cpu()
        self._last_external_inflight = self._read_external_inflight() if self._inflight == 0 else 0

    def snapshot(self) -> HeadroomSnapshot:
        now = time.monotonic()
        self._refresh_system_metrics(now)
        effective_inflight = max(self._inflight, self._last_external_inflight)
        pg_active = self._pg_active if (now - self._pg_sampled_at) <= max(10.0, self._sample_ttl_s * 5) else None
        if self._override_mode is not None:
            mode = self._override_mode
        else:
            mode = self._classify(effective_inflight, self._last_cpu_util, self._last_load_per_cpu, pg_active)
        return HeadroomSnapshot(
            mode=mode,
            inflight_requests=effective_inflight,
            peak_inflight_requests=self._peak_inflight,
            cpu_utilization=self._last_cpu_util,
            load_per_cpu=self._last_load_per_cpu,
            pg_active_queries=pg_active,
            sampled_at=now,
        )

    def _classify(
        self,
        inflight: int,
        cpu_util: float | None,
        load_per_cpu: float | None,
        pg_active: int | None,
    ) -> HeadroomMode:
        if (
            inflight >= self._high_inflight
            or (cpu_util is not None and cpu_util >= self._high_cpu)
            or (load_per_cpu is not None and load_per_cpu >= self._high_load_per_cpu)
            or (pg_active is not None and pg_active >= self._high_pg_active)
        ):
            return HeadroomMode.CONSTRAINED
        if (
            inflight >= self._moderate_inflight
            or (cpu_util is not None and cpu_util >= self._moderate_cpu)
            or (load_per_cpu is not None and load_per_cpu >= self._moderate_load_per_cpu)
            or (pg_active is not None and pg_active >= self._moderate_pg_active)
        ):
            return HeadroomMode.MODERATE
        return HeadroomMode.HIGH

    def allows(self, tier: str) -> bool:
        if tier == "critical":
            return True
        mode = self.snapshot().mode
        if tier == "fast_lane":
            return mode != HeadroomMode.CONSTRAINED
        if tier in ("proactive_rebuild", "relation_fanout", "warmer"):
            return mode == HeadroomMode.HIGH
        return mode != HeadroomMode.CONSTRAINED

    def debounce_multiplier(self) -> float:
        mode = self.snapshot().mode
        if mode == HeadroomMode.CONSTRAINED:
            return 8.0
        if mode == HeadroomMode.MODERATE:
            return 3.0
        return 1.0

    def proactive_budget(
        self,
        *,
        doc_budget: int,
        cpu_budget_s: float,
        wall_budget_s: float = 2.5,
    ) -> tuple[int, float, float, bool]:
        """Return ``(doc_budget, cpu_budget_s, wall_budget_s, hot_only)`` for current headroom."""
        mode = self.snapshot().mode
        if mode == HeadroomMode.CONSTRAINED:
            self._stats["deferred_rebuilds"] += 1
            return 0, 0.0, 0.0, True
        if mode == HeadroomMode.MODERATE:
            return max(1, doc_budget // 3), cpu_budget_s * 0.5, wall_budget_s * 0.5, True
        return doc_budget, cpu_budget_s, wall_budget_s, False

    def note_deferred(self, kind: str) -> None:
        key = f"deferred_{kind}"
        if key in self._stats:
            self._stats[key] += 1

    def status(self) -> dict[str, Any]:
        snap = self.snapshot().to_dict()
        snap["stats"] = dict(self._stats)
        return snap

    def reset(self) -> None:
        self._inflight = 0
        self._peak_inflight = 0
        self._last_external_inflight = 0
        self._pg_active = None
        self._pg_sampled_at = 0.0
        self._last_sys_sample_at = 0.0
        self._override_mode = None
        for k in self._stats:
            self._stats[k] = 0


headroom_gate = HeadroomGate()


class HeadroomMiddleware:
    """Zero-allocation ASGI middleware tracking active foreground HTTP requests."""

    _IGNORE_PREFIXES = ("/health", "/admin/")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path") or ""
        if path.startswith(self._IGNORE_PREFIXES):
            return await self.app(scope, receive, send)
        headroom_gate.begin_request()
        try:
            return await self.app(scope, receive, send)
        finally:
            headroom_gate.end_request()
