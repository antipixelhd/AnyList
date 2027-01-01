"""Per-key debounce & trailing-edge coalescer for background read-model rebuilds.

Prevents rapid write bursts (e.g. rating 10 titles or checking off episodes in
quick succession) from firing 10 overlapping PostgreSQL read-model rebuilds.
When ``ANYLIST_RAM_BUDGET_MB == 0`` and ``ANYLIST_REBUILD_DEBOUNCE_SECONDS`` is
unset, debounce defaults to ``0.0`` so unit tests execute immediately with zero
artificial delay.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Any

from core.config import settings
from core.headroom import HeadroomMode, headroom_gate
from core.ram_budget import budget_manager

log = logging.getLogger(__name__)


def debounce_seconds() -> float:
    explicit = getattr(settings, "anylist_rebuild_debounce_seconds", None)
    if explicit is not None:
        return max(0.0, float(explicit))
    return 1.5 if budget_manager.budget_mb > 0 else 0.0


class RebuildCoalescer:
    """Coalesce rapid per-key rebuild requests with trailing-edge guarantee."""

    def __init__(self) -> None:
        self._timers: dict[tuple[str, Any], asyncio.Task] = {}
        self._running: set[tuple[str, Any]] = set()
        self._rerun: dict[tuple[str, Any], Callable[[], Awaitable[Any]]] = {}
        self._stats = {
            "scheduled": 0,
            "coalesced": 0,
            "executed": 0,
            "trailing_reruns": 0,
            "deferred_for_headroom": 0,
        }

    def schedule(
        self,
        bucket: str,
        key: Any,
        runner: Callable[[], Awaitable[Any]],
        *,
        delay: float | None = None,
    ) -> bool:
        """Schedule a coalesced async rebuild. Returns True if newly scheduled."""
        base_delay = debounce_seconds() if delay is None else max(0.0, float(delay))
        delay_s = base_delay * headroom_gate.debounce_multiplier() if base_delay > 0 else 0.0
        slot = (bucket, key)
        if slot in self._running:
            self._rerun[slot] = runner
            self._stats["coalesced"] += 1
            return False

        existing = self._timers.get(slot)
        if existing is not None and not existing.done():
            existing.cancel()
            self._stats["coalesced"] += 1
        else:
            self._stats["scheduled"] += 1

        async def _delayed():
            try:
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
                # Under CONSTRAINED load (e.g. traffic/CPU spike), yield back to
                # foreground readers briefly before executing background rebuilds.
                if base_delay > 0:
                    waited = 0
                    while headroom_gate.snapshot().mode == HeadroomMode.CONSTRAINED and waited < 3:
                        self._stats["deferred_for_headroom"] += 1
                        headroom_gate.note_deferred("rebuilds")
                        await asyncio.sleep(min(10.0, max(1.0, base_delay * 2.0)))
                        waited += 1
                self._timers.pop(slot, None)
                self._running.add(slot)
                try:
                    current = runner
                    while True:
                        self._stats["executed"] += 1
                        await current()
                        trailing = self._rerun.pop(slot, None)
                        if trailing is None:
                            break
                        self._stats["trailing_reruns"] += 1
                        current = trailing
                finally:
                    self._running.discard(slot)
                    self._rerun.pop(slot, None)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("Coalesced rebuild failed for %s", slot, exc_info=True)

        task = asyncio.create_task(_delayed())
        self._timers[slot] = task
        return True

    def stats(self) -> dict[str, Any]:
        return {
            **self._stats,
            "debounce_seconds": debounce_seconds(),
            "pending_timers": len(self._timers),
            "running": len(self._running),
        }

    def reset(self) -> None:
        for task in list(self._timers.values()):
            if not task.done():
                task.cancel()
        self._timers.clear()
        self._running.clear()
        self._rerun.clear()
        for k in self._stats:
            self._stats[k] = 0


coalescer = RebuildCoalescer()
