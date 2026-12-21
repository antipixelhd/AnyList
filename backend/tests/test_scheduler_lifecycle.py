import asyncio
import os
import unittest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("SECRET_KEY", "scheduler-lifecycle-tests")

from core.scheduler import running_jobs


class SchedulerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_failure_cancels_siblings_and_reaches_owner(self):
        started = asyncio.Event()
        cleaned = asyncio.Event()

        async def companion():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                cleaned.set()

        async def broken():
            await started.wait()
            raise RuntimeError("scheduler fixture failure")

        with self.assertRaisesRegex(RuntimeError, "scheduler fixture failure"):
            async with running_jobs(companion, broken):
                await asyncio.Event().wait()
        self.assertTrue(cleaned.is_set())

    async def test_shutdown_waits_for_scheduler_cleanup(self):
        started = asyncio.Event()
        cleaned = asyncio.Event()

        async def scheduler():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()

        async with running_jobs(scheduler):
            await started.wait()
        self.assertTrue(cleaned.is_set())

    async def test_scheduled_children_finish_cleanup_before_worker_handover(self):
        from contextlib import asynccontextmanager
        from unittest.mock import patch
        from core import scheduler

        stopped = asyncio.Event()

        async def child():
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                stopped.set()

        @asynccontextmanager
        async def jobs():
            scheduler._spawn_sync(child())
            await asyncio.sleep(0)
            yield

        with patch.object(scheduler, "_background_jobs", jobs):
            async with scheduler.background_jobs():
                self.assertFalse(stopped.is_set())
            self.assertTrue(stopped.is_set())
