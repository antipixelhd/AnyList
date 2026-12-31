"""Small rolling host history, sampled once by the primary API process."""
import asyncio
from collections import deque
import logging
import time

import psutil

from core.admin_health import _disk_check

logger = logging.getLogger(__name__)
INTERVAL = 5


class InstanceMetrics:
    def __init__(self):
        self.history = deque(maxlen=300 // INTERVAL)
        self.latest = None
        self.previous_cpu = None

    def read(self):
        # to_thread may switch threads. Keep our own baseline for CPU deltas.
        cpu = psutil.cpu_times()
        total = sum(cpu) - getattr(cpu, "guest", 0) - getattr(cpu, "guest_nice", 0)
        idle = cpu.idle + getattr(cpu, "iowait", 0)
        usage = None
        if self.previous_cpu:
            old_total, old_idle = self.previous_cpu
            if total > old_total:
                usage = round(100 * max(0, min(1, 1 - (idle - old_idle) / (total - old_total))), 1)
        self.previous_cpu = total, idle
        ram = psutil.virtual_memory()
        process = psutil.Process()
        now = time.time()
        disk = _disk_check()["details"]
        return {
            "ts": int(now * 1000), "cpu": usage, "memory": ram.percent,
            "cores": psutil.cpu_count(), "memory_total": ram.total,
            "memory_used": ram.total - ram.available, "rss": process.memory_info().rss,
            "uptime": int(now - process.create_time()),
            "disk_used": disk.get("used_bytes"), "disk_total": disk.get("total_bytes"),
        }

    async def run(self):
        while True:
            try:
                sample = await asyncio.to_thread(self.read)
                self.history.append({k: sample[k] for k in ("ts", "cpu", "memory")})
                self.latest = sample
            except Exception:
                logger.exception("Could not sample instance metrics")
            await asyncio.sleep(INTERVAL)

    def snapshot(self):
        return {"latest": self.latest, "history": list(self.history)}


metrics = InstanceMetrics()
