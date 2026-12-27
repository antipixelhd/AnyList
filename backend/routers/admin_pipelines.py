"""Admin-only automatic job and PostgreSQL maintenance diagnostics."""
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from core.pipelines import build_pipeline_snapshot
from db import get_db
from dependencies import require_admin
from models.users import User


router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])
DB = Annotated[AsyncSession, Depends(get_db, scope="function")]


@router.get("/pipelines")
async def get_admin_pipelines(db: DB, response: Response, _: Annotated[User, Depends(require_admin)]):
    response.headers["Cache-Control"] = "no-store"
    return await build_pipeline_snapshot(db)
