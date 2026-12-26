"""Admin-only unified runtime and data health endpoint."""
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from core.admin_health import build_health_snapshot
from db import get_db
from dependencies import require_admin
from models.users import User


router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])
DB = Annotated[AsyncSession, Depends(get_db, scope="function")]


@router.get("/health")
async def get_admin_health(db: DB, response: Response, _: Annotated[User, Depends(require_admin)]):
    response.headers["Cache-Control"] = "no-store"
    return await build_health_snapshot(db)
