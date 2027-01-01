"""Shared variable RAM budget coordinator and threshold warning telemetry.

Maps a single operator-configured budget (``ANYLIST_RAM_BUDGET_MB``) across
AnyList's in-process compressed caches, RAM-resident read models, local search
caches, and low-churn priority warming:

1. **Non-wasteful scaling for large budgets**: each subsystem has an explicit
   ``efficient_max_mb`` ceiling so oversized budgets leave unused headroom
   rather than stuffing the entire database into Python memory.
2. **Graceful downscale / disable for small budgets**: ``budget_mb == 0``
   preserves legacy conservative defaults with optional tiers turned off; small
   positive budgets scale existing caches smoothly and gate optional tiers by
   ``min_budget_mb``.
3. **Soft budget with wiggle room + threshold warnings**: subsystems track
   estimated resident bytes against a soft limit and evict only at
   ``soft_limit * wiggle_ratio`` (default ``1.20``), logging rate-limited
   warnings when soft thresholds are crossed so stress tests can observe real
   pressure.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import os
import time
from typing import Any

from core.config import settings

log = logging.getLogger(__name__)
MIB = 1024 * 1024
_WARNING_COOLDOWN_SECONDS = 60.0
_MAX_WARNING_HISTORY = 50


@dataclass(frozen=True)
class SubsystemPolicy:
    """Sizing rules for one RAM-managed cache subsystem."""

    name: str
    description: str
    # Exact fallback behavior when ANYLIST_RAM_BUDGET_MB == 0.
    legacy_maxsize: int
    legacy_max_bytes: int | None
    # Minimum total budget (MiB) needed to enable this subsystem.
    min_budget_mb: int
    # Proportional water-filling weight when budget_mb > 0.
    weight: float
    # Floor when active under a small positive budget (MiB).
    min_active_mb: float
    # Anti-waste ceiling: even huge budgets never grow this subsystem past here.
    efficient_max_mb: float
    # Max entries scaling: scaled linearly with allocated bytes up to this cap.
    efficient_max_entries: int
    # Optional subsystem: disabled when budget_mb == 0 or < min_budget_mb.
    optional: bool = False


@dataclass(frozen=True)
class SubsystemAllocation:
    name: str
    enabled: bool
    maxsize: int
    soft_max_bytes: int | None
    hard_max_bytes: int | None
    allocated_mb: float
    efficient_max_mb: float


@dataclass(frozen=True)
class WarmerConfig:
    enabled: bool
    max_read_model_targets: int
    max_search_warm_terms: int
    interval_seconds: int
    startup_delay_seconds: int
    pg_prewarm_enabled: bool
    stop_at_budget_ratio: float


# Water-filling weights total ~100 across all subsystems.
# Efficient ceilings sum to ~1,680 MiB compressed (~10-14 GiB raw JSON).
POLICIES: dict[str, SubsystemPolicy] = {
    "read_models": SubsystemPolicy(
        name="read_models",
        description="Compressed RAM mirror for hot read_model_documents (details, careers, profile lists, game browse)",
        legacy_maxsize=0,
        legacy_max_bytes=0,
        min_budget_mb=64,
        weight=30.0,
        min_active_mb=16.0,
        efficient_max_mb=512.0,
        efficient_max_entries=25_000,
        optional=True,
    ),
    "local_search": SubsystemPolicy(
        name="local_search",
        description="Viewer-neutral local title/game/contributor search candidates",
        legacy_maxsize=0,
        legacy_max_bytes=0,
        min_budget_mb=64,
        weight=10.0,
        min_active_mb=8.0,
        efficient_max_mb=128.0,
        efficient_max_entries=12_000,
        optional=True,
    ),
    "stats_overviews": SubsystemPolicy(
        name="stats_overviews",
        description="Immutable generation-keyed UserStatsSnapshot overview payloads",
        legacy_maxsize=0,
        legacy_max_bytes=0,
        min_budget_mb=64,
        weight=5.0,
        min_active_mb=4.0,
        efficient_max_mb=64.0,
        efficient_max_entries=4_000,
        optional=True,
    ),
    "tmdb_http": SubsystemPolicy(
        name="tmdb_http",
        description="Compressed TMDB API response cache",
        legacy_maxsize=2000,
        legacy_max_bytes=24 * MIB,
        min_budget_mb=0,
        weight=15.0,
        min_active_mb=4.0,
        efficient_max_mb=256.0,
        efficient_max_entries=40_000,
        optional=False,
    ),
    "tvdb_http": SubsystemPolicy(
        name="tvdb_http",
        description="Compressed TVDB API response cache",
        legacy_maxsize=2000,
        legacy_max_bytes=16 * MIB,
        min_budget_mb=0,
        weight=8.0,
        min_active_mb=2.0,
        efficient_max_mb=128.0,
        efficient_max_entries=25_000,
        optional=False,
    ),
    "browse_snapshots": SubsystemPolicy(
        name="browse_snapshots",
        description="Public Browse section + timeline snapshots",
        legacy_maxsize=64,
        legacy_max_bytes=12 * MIB,
        min_budget_mb=0,
        weight=8.0,
        min_active_mb=2.0,
        efficient_max_mb=128.0,
        efficient_max_entries=1_024,
        optional=False,
    ),
    "browse_providers": SubsystemPolicy(
        name="browse_providers",
        description="TMDB watch-provider lists per region",
        legacy_maxsize=64,
        legacy_max_bytes=2 * MIB,
        min_budget_mb=0,
        weight=1.0,
        min_active_mb=1.0,
        efficient_max_mb=16.0,
        efficient_max_entries=512,
        optional=False,
    ),
    "screen_browse_pages": SubsystemPolicy(
        name="screen_browse_pages",
        description="Public ranked and search screen candidate pages",
        legacy_maxsize=64,
        legacy_max_bytes=8 * MIB,
        min_budget_mb=0,
        weight=6.0,
        min_active_mb=2.0,
        efficient_max_mb=96.0,
        efficient_max_entries=2_048,
        optional=False,
    ),
    "contributor_browse": SubsystemPolicy(
        name="contributor_browse",
        description="Public people and studio browse directory pages",
        legacy_maxsize=96,
        legacy_max_bytes=8 * MIB,
        min_budget_mb=0,
        weight=6.0,
        min_active_mb=2.0,
        efficient_max_mb=96.0,
        efficient_max_entries=2_048,
        optional=False,
    ),
    "chronological_discovery": SubsystemPolicy(
        name="chronological_discovery",
        description="180-day chronological release-event windows",
        legacy_maxsize=64,
        legacy_max_bytes=None,
        min_budget_mb=0,
        weight=4.0,
        min_active_mb=2.0,
        efficient_max_mb=64.0,
        efficient_max_entries=2_048,
        optional=False,
    ),
    "contributor_evidence": SubsystemPolicy(
        name="contributor_evidence",
        description="Public contributor eligibility summary cache",
        legacy_maxsize=512,
        legacy_max_bytes=None,
        min_budget_mb=0,
        weight=3.0,
        min_active_mb=1.0,
        efficient_max_mb=48.0,
        efficient_max_entries=32_768,
        optional=False,
    ),
    "contributor_candidates": SubsystemPolicy(
        name="contributor_candidates",
        description="Quick-search contributor candidate shortlists",
        legacy_maxsize=128,
        legacy_max_bytes=None,
        min_budget_mb=0,
        weight=2.0,
        min_active_mb=1.0,
        efficient_max_mb=32.0,
        efficient_max_entries=8_192,
        optional=False,
    ),
    "catalog_category_evidence": SubsystemPolicy(
        name="catalog_category_evidence",
        description="Shared title category/exclusion evidence cache",
        legacy_maxsize=512,
        legacy_max_bytes=None,
        min_budget_mb=0,
        weight=2.0,
        min_active_mb=1.0,
        efficient_max_mb=24.0,
        efficient_max_entries=32_768,
        optional=False,
    ),
}


def compute_allocations(
    budget_mb: int,
    *,
    wiggle_ratio: float = 1.20,
) -> tuple[dict[str, SubsystemAllocation], float]:
    """Compute per-subsystem allocations via water-filling with anti-waste caps.

    Returns ``(allocations_by_name, unallocated_headroom_mb)``.
    """
    budget = max(0, int(budget_mb))
    wiggle = max(1.0, float(wiggle_ratio))

    if budget == 0:
        result: dict[str, SubsystemAllocation] = {}
        for name, policy in POLICIES.items():
            enabled = not policy.optional
            soft = policy.legacy_max_bytes if enabled else 0
            hard = int(soft * wiggle) if (enabled and soft) else soft
            alloc_mb = (soft / MIB) if soft else 0.0
            result[name] = SubsystemAllocation(
                name=name,
                enabled=enabled,
                maxsize=policy.legacy_maxsize if enabled else 0,
                soft_max_bytes=soft if enabled else 0,
                hard_max_bytes=hard if enabled else 0,
                allocated_mb=round(alloc_mb, 2),
                efficient_max_mb=policy.efficient_max_mb,
            )
        return result, 0.0

    active = {
        name: policy
        for name, policy in POLICIES.items()
        if budget >= policy.min_budget_mb
    }

    # Water-filling: distribute budget_mb proportionally by weight, capping every
    # active subsystem at policy.efficient_max_mb and redistributing surplus.
    assigned_mb: dict[str, float] = {name: 0.0 for name in active}
    remaining = float(budget)
    uncapped = set(active.keys())

    while remaining > 0.01 and uncapped:
        total_weight = sum(active[name].weight for name in uncapped)
        if total_weight <= 0:
            break
        progressed = False
        next_uncapped = set(uncapped)
        distributed = 0.0
        for name in list(uncapped):
            policy = active[name]
            share = remaining * (policy.weight / total_weight)
            room = policy.efficient_max_mb - assigned_mb[name]
            if share >= room - 1e-6:
                assigned_mb[name] = policy.efficient_max_mb
                distributed += room
                next_uncapped.discard(name)
                progressed = True
            else:
                assigned_mb[name] += share
                distributed += share
        remaining = max(0.0, remaining - distributed)
        uncapped = next_uncapped
        if not progressed:
            break

    # Ensure every active non-optional subsystem gets at least a small usable floor
    # even at very tiny budgets (e.g. budget_mb=16) without exceeding its cap.
    for name, policy in active.items():
        if not policy.optional:
            assigned_mb[name] = min(policy.efficient_max_mb, max(1.0, assigned_mb[name]))
        elif assigned_mb[name] < policy.min_active_mb:
            assigned_mb[name] = min(policy.efficient_max_mb, policy.min_active_mb)

    allocations: dict[str, SubsystemAllocation] = {}
    for name, policy in POLICIES.items():
        if name not in active:
            allocations[name] = SubsystemAllocation(
                name=name,
                enabled=False,
                maxsize=0,
                soft_max_bytes=0,
                hard_max_bytes=0,
                allocated_mb=0.0,
                efficient_max_mb=policy.efficient_max_mb,
            )
            continue
        alloc_mb = assigned_mb[name]
        soft_bytes = max(256 * 1024, int(alloc_mb * MIB))
        hard_bytes = max(soft_bytes, int(soft_bytes * wiggle))
        # Scale entry limit proportionally with allocated share of efficient_max_mb,
        # never dropping below legacy_maxsize for non-optional caches when budget >= 64.
        fill_fraction = min(1.0, alloc_mb / max(1.0, policy.efficient_max_mb))
        scaled_entries = max(32, int(round(policy.efficient_max_entries * fill_fraction)))
        if not policy.optional and budget >= 64:
            scaled_entries = max(policy.legacy_maxsize, scaled_entries)
        allocations[name] = SubsystemAllocation(
            name=name,
            enabled=True,
            maxsize=min(policy.efficient_max_entries, scaled_entries),
            soft_max_bytes=soft_bytes,
            hard_max_bytes=hard_bytes,
            allocated_mb=round(alloc_mb, 2),
            efficient_max_mb=policy.efficient_max_mb,
        )

    total_allocated = sum(a.allocated_mb for a in allocations.values())
    headroom = round(max(0.0, float(budget) - total_allocated), 2)
    return allocations, headroom


def compute_warmer_config(
    budget_mb: int,
    *,
    explicit_enabled: bool | None = None,
) -> WarmerConfig:
    """Scale low-churn background warming conservatively with the RAM budget."""
    budget = max(0, int(budget_mb))
    if explicit_enabled is False:
        return WarmerConfig(False, 0, 0, 1200, 15, False, 0.75)
    enabled = explicit_enabled is True or budget >= 256
    if not enabled:
        return WarmerConfig(False, 0, 0, 1200, 15, False, 0.75)
    if budget < 512:
        max_docs, max_terms = 80, 16
    elif budget < 1024:
        max_docs, max_terms = 250, 32
    elif budget < 2048:
        max_docs, max_terms = 600, 64
    else:
        # Cap priority warming at 1,500 hot documents even on huge RAM servers.
        max_docs, max_terms = 1500, 128
    return WarmerConfig(
        enabled=True,
        max_read_model_targets=max_docs,
        max_search_warm_terms=max_terms,
        interval_seconds=1200,  # 20 min cadence: keeps buffers hot with near-zero churn
        startup_delay_seconds=12,
        pg_prewarm_enabled=True,
        stop_at_budget_ratio=0.75,
    )


def per_process_budget_mb(total_budget_mb: int, api_read_workers: int = 0) -> int:
    """Divide ``ANYLIST_RAM_BUDGET_MB`` across primary + N read workers so total RSS stays bounded."""
    budget = max(0, int(total_budget_mb))
    workers = max(0, int(api_read_workers))
    if budget == 0:
        return budget
    if _rust_read_sidecar_enabled():
        # Keep the existing per-process minimum viable even when the sidecar
        # request is larger than the configured aggregate budget.
        minimum_total = 16 * (1 + workers)
        sidecar_mb = min(_rust_read_sidecar_budget_mb(), max(0, budget - minimum_total))
        budget -= sidecar_mb
    if workers == 0:
        return budget
    share = budget // (1 + workers)
    # Keep optional RAM tiers active whenever the operator allocated enough aggregate headroom.
    if budget >= 64 * (1 + workers):
        return max(64, share)
    return max(16, share)


def _rust_read_sidecar_enabled() -> bool:
    return os.getenv("RUST_READ_SIDECAR", "").strip().lower() in {"1", "true", "yes"}


def _rust_read_sidecar_budget_mb() -> int:
    raw = os.getenv("RUST_READ_RAM_BUDGET_MB", "64")
    try:
        requested = int(raw)
    except (TypeError, ValueError):
        requested = 64
    return max(0, min(requested, 32768))


class RamBudgetManager:
    """Central registry, dynamic resizer, and soft-limit warning tracker."""

    def __init__(self) -> None:
        reader_count = int(os.getenv("ANYLIST_READER_COUNT", "0") or 0) or settings.api_read_workers
        self._budget_mb: int = per_process_budget_mb(settings.anylist_ram_budget_mb, reader_count)
        self._wiggle_ratio: float = settings.anylist_ram_wiggle_ratio
        self._warn_ratio: float = settings.anylist_ram_warn_ratio
        self._explicit_warmer: bool | None = settings.anylist_ram_warmer_enabled
        self._allocations, self._headroom_mb = compute_allocations(
            self._budget_mb, wiggle_ratio=self._wiggle_ratio
        )
        self._caches: dict[str, Any] = {}
        self._last_warn_at: dict[tuple[str, str], float] = {}
        self._warning_counts: dict[str, int] = {}
        self._recent_warnings: deque[dict[str, Any]] = deque(maxlen=_MAX_WARNING_HISTORY)

    @property
    def budget_mb(self) -> int:
        return self._budget_mb

    @property
    def wiggle_ratio(self) -> float:
        return self._wiggle_ratio

    @property
    def warn_ratio(self) -> float:
        return self._warn_ratio

    @property
    def effective_soft_bytes(self) -> int:
        return sum((a.soft_max_bytes or 0) for a in self._allocations.values() if a.enabled)

    @property
    def effective_hard_bytes(self) -> int:
        return sum((a.hard_max_bytes or 0) for a in self._allocations.values() if a.enabled)

    def allocation(self, name: str) -> SubsystemAllocation:
        if name not in self._allocations:
            raise KeyError(f"Unknown RAM budget subsystem: {name}")
        return self._allocations[name]

    def is_enabled(self, name: str) -> bool:
        return self.allocation(name).enabled

    def warmer_config(self) -> WarmerConfig:
        return compute_warmer_config(self._budget_mb, explicit_enabled=self._explicit_warmer)

    def register(self, name: str, cache: Any) -> SubsystemAllocation:
        alloc = self.allocation(name)
        self._caches[name] = cache
        cache.apply_allocation(alloc, manager=self)
        return alloc

    def reconfigure(
        self,
        *,
        budget_mb: int | None = None,
        wiggle_ratio: float | None = None,
        warn_ratio: float | None = None,
        warmer_enabled: bool | None = None,
    ) -> dict[str, SubsystemAllocation]:
        if budget_mb is not None:
            self._budget_mb = max(0, int(budget_mb))
        if wiggle_ratio is not None:
            self._wiggle_ratio = max(1.0, float(wiggle_ratio))
        if warn_ratio is not None:
            self._warn_ratio = min(1.0, max(0.5, float(warn_ratio)))
        if warmer_enabled is not None:
            self._explicit_warmer = warmer_enabled
        self._allocations, self._headroom_mb = compute_allocations(
            self._budget_mb, wiggle_ratio=self._wiggle_ratio
        )
        for name, cache in list(self._caches.items()):
            alloc = self._allocations.get(name)
            if alloc is not None:
                cache.apply_allocation(alloc, manager=self)
        return dict(self._allocations)

    def _emit_warning(self, scope: str, level: str, *, used_bytes: int, soft_bytes: int, hard_bytes: int) -> None:
        now = time.monotonic()
        key = (scope, level)
        last = self._last_warn_at.get(key)
        if last is not None and now - last < _WARNING_COOLDOWN_SECONDS:
            return
        self._last_warn_at[key] = now
        self._warning_counts[scope] = self._warning_counts.get(scope, 0) + 1
        ratio = (used_bytes / soft_bytes) if soft_bytes > 0 else 0.0
        event = {
            "scope": scope,
            "level": level,
            "used_mb": round(used_bytes / MIB, 2),
            "soft_limit_mb": round(soft_bytes / MIB, 2),
            "hard_limit_mb": round(hard_bytes / MIB, 2),
            "ratio": round(ratio, 3),
            "timestamp": time.time(),
        }
        self._recent_warnings.append(event)
        log.warning(
            "ANYLIST_RAM_BUDGET_%s scope=%s used_mb=%.2f soft_limit_mb=%.2f hard_limit_mb=%.2f ratio=%.2f",
            level.upper(),
            scope,
            event["used_mb"],
            event["soft_limit_mb"],
            event["hard_limit_mb"],
            event["ratio"],
        )

    def observe_usage(self, name: str, used_bytes: int, soft_bytes: int | None, hard_bytes: int | None) -> None:
        """Check subsystem and aggregate soft-budget thresholds without blocking writes."""
        if soft_bytes and soft_bytes > 0:
            hard = hard_bytes or soft_bytes
            if used_bytes >= soft_bytes:
                self._emit_warning(name, "soft_exceeded", used_bytes=used_bytes, soft_bytes=soft_bytes, hard_bytes=hard)
            elif used_bytes >= int(soft_bytes * self._warn_ratio):
                self._emit_warning(name, "soft_approaching", used_bytes=used_bytes, soft_bytes=soft_bytes, hard_bytes=hard)

        total_soft = self.effective_soft_bytes
        if total_soft > 0:
            total_used = self.total_bytes()
            total_hard = self.effective_hard_bytes
            if total_used >= total_soft:
                self._emit_warning("total", "soft_exceeded", used_bytes=total_used, soft_bytes=total_soft, hard_bytes=total_hard)
            elif total_used >= int(total_soft * self._warn_ratio):
                self._emit_warning("total", "soft_approaching", used_bytes=total_used, soft_bytes=total_soft, hard_bytes=total_hard)

    def total_bytes(self) -> int:
        return sum(getattr(cache, "total_bytes", 0) for cache in self._caches.values())

    def total_ratio(self) -> float:
        soft = self.effective_soft_bytes
        return (self.total_bytes() / soft) if soft > 0 else 0.0

    def clear_all(self) -> dict[str, int]:
        cleared: dict[str, int] = {}
        for name, cache in list(self._caches.items()):
            cleared[name] = len(cache) if hasattr(cache, "__len__") else 0
            cache.clear()
        return cleared

    def reset_warnings(self) -> None:
        self._last_warn_at.clear()
        self._warning_counts.clear()
        self._recent_warnings.clear()

    def snapshot(self) -> dict[str, Any]:
        subsystems: dict[str, Any] = {}
        total_used = 0
        total_raw = 0
        total_hits = 0
        total_misses = 0
        total_evictions = 0
        for name, alloc in self._allocations.items():
            cache = self._caches.get(name)
            stats = cache.stats() if cache is not None and hasattr(cache, "stats") else None
            used = stats["bytes"] if stats else 0
            raw = stats["raw_bytes"] if stats else 0
            hits = stats["hits"] if stats else 0
            misses = stats["misses"] if stats else 0
            evictions = stats["evictions"] if stats else 0
            total_used += used
            total_raw += raw
            total_hits += hits
            total_misses += misses
            total_evictions += evictions
            subsystems[name] = {
                "enabled": alloc.enabled,
                "allocated_mb": alloc.allocated_mb,
                "efficient_max_mb": alloc.efficient_max_mb,
                "soft_limit_bytes": alloc.soft_max_bytes,
                "hard_limit_bytes": alloc.hard_max_bytes,
                "maxsize": alloc.maxsize,
                "registered": cache is not None,
                "entries": stats["entries"] if stats else 0,
                "bytes": used,
                "used_mb": round(used / MIB, 2),
                "raw_bytes": raw,
                "compression_ratio": round(raw / used, 2) if used > 0 and raw > 0 else None,
                "hits": hits,
                "misses": misses,
                "hit_rate": round(hits / (hits + misses), 4) if (hits + misses) > 0 else None,
                "evictions": evictions,
                "warnings": self._warning_counts.get(name, 0),
            }
        warmer = self.warmer_config()
        soft_bytes = self.effective_soft_bytes
        return {
            "configured_budget_mb": self._budget_mb,
            "mode": "legacy" if self._budget_mb == 0 else "budgeted",
            "effective_soft_budget_mb": round(soft_bytes / MIB, 2),
            "effective_hard_budget_mb": round(self.effective_hard_bytes / MIB, 2),
            "unallocated_headroom_mb": self._headroom_mb,
            "wiggle_ratio": self._wiggle_ratio,
            "warn_ratio": self._warn_ratio,
            "total_used_bytes": total_used,
            "total_used_mb": round(total_used / MIB, 2),
            "total_raw_bytes": total_raw,
            "overall_compression_ratio": round(total_raw / total_used, 2) if total_used > 0 and total_raw > 0 else None,
            "utilization_ratio": round(total_used / soft_bytes, 4) if soft_bytes > 0 else 0.0,
            "total_hits": total_hits,
            "total_misses": total_misses,
            "overall_hit_rate": round(total_hits / (total_hits + total_misses), 4) if (total_hits + total_misses) > 0 else None,
            "total_evictions": total_evictions,
            "warmer": {
                "enabled": warmer.enabled,
                "max_read_model_targets": warmer.max_read_model_targets,
                "max_search_warm_terms": warmer.max_search_warm_terms,
                "interval_seconds": warmer.interval_seconds,
                "pg_prewarm_enabled": warmer.pg_prewarm_enabled,
            },
            "recent_warnings": list(self._recent_warnings),
            "subsystems": subsystems,
        }


budget_manager = RamBudgetManager()
