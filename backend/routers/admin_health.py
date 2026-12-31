"""Admin-only unified runtime and data health endpoint."""
import asyncio
import logging
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from core.admin_health import build_health_snapshot, data_health_check
from core.instance_metrics import metrics
from db import AsyncSessionLocal, get_db
from dependencies import require_admin
from models.users import User


router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])
DB = Annotated[AsyncSession, Depends(get_db, scope="function")]


@router.get("/health")
async def get_admin_health(db: DB, response: Response, _: Annotated[User, Depends(require_admin)]):
    response.headers["Cache-Control"] = "no-store"
    return await build_health_snapshot(db)


@router.get("/health/quick")
async def quick_health(db: DB, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await build_health_snapshot(db, include_data=False)


@router.get("/metrics")
async def instance_metrics(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return metrics.snapshot()


class DashboardReport:
    """Share one scan across dashboard visits without caching operator API reads."""

    def __init__(self):
        self.report = None
        self.expires = 0
        self.task = None

    async def build(self):
        try:
            async with AsyncSessionLocal() as db:
                report = await data_health_check(db)
            self.report = report
            self.expires = time.monotonic() + 60
        except Exception:
            logging.getLogger(__name__).exception("Dashboard health scan failed")
            return False
        return True

    async def read(self, refresh=False):
        if self.task is None or self.task.done():
            if not refresh and time.monotonic() < self.expires:
                return self.report
            self.task = asyncio.create_task(self.build())
        # Leave the scan running across short proxy requests and navigation.
        task = self.task
        done, _ = await asyncio.wait([task], timeout=8)
        if done:
            if not task.result():
                raise HTTPException(503, "Health scan failed")
            return self.report
        return None

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


dashboard = DashboardReport()


@router.get("/health/data")
async def dashboard_data_health(response: Response, refresh: bool = False):
    response.headers["Cache-Control"] = "no-store"
    report = await dashboard.read(refresh)
    if report is None:
        response.status_code = 202
    return report
