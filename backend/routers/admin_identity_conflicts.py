"""Admin-only review workflow for held media identity relinks."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.identity_correction import (
    AUDIT_KIND,
    REVIEW_KIND,
    _record_snapshot,
    apply_relink,
    evaluate_relink,
)
from db import get_db
from dependencies import require_admin
from models.catalogue import MetadataSnapshot
from models.media import Media
from models.users import User

router = APIRouter(
    prefix="/admin/identity-conflicts",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)
DB = Annotated[AsyncSession, Depends(get_db, scope="function")]
Admin = Annotated[User, Depends(require_admin)]


class RelinkEvidence(BaseModel):
    note: str | None = Field(default=None, max_length=2000)
    source: str | None = Field(default=None, max_length=120)


def _ids(snapshot: MetadataSnapshot) -> tuple[int, int]:
    payload = snapshot.payload or {}
    try:
        duplicate = int(payload["duplicate_media_id"])
        canonical = int(payload["canonical_media_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Identity review has invalid media ids") from exc
    if duplicate <= 0 or canonical <= 0 or duplicate == canonical:
        raise HTTPException(status_code=422, detail="Identity review has invalid media ids")
    return duplicate, canonical


async def _snapshot_or_404(db: AsyncSession, conflict_id: int) -> MetadataSnapshot:
    snapshot = await db.scalar(
        select(MetadataSnapshot).where(
            MetadataSnapshot.id == conflict_id,
            MetadataSnapshot.provider == "internal",
            MetadataSnapshot.kind == REVIEW_KIND,
        )
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Identity conflict not found")
    return snapshot


async def _view(db: AsyncSession, snapshot: MetadataSnapshot) -> dict:
    duplicate_id, canonical_id = _ids(snapshot)
    media = await db.scalars(select(Media).where(Media.id.in_((duplicate_id, canonical_id))))
    titles = {row.id: row.title for row in media}
    payload = snapshot.payload or {}
    return {
        "id": snapshot.id,
        "external_id": snapshot.external_id,
        "status": (snapshot.coverage or {}).get("status", "held"),
        "created_at": snapshot.fetched_at,
        "duplicate": {"id": duplicate_id, "title": titles.get(duplicate_id)},
        "canonical": {"id": canonical_id, "title": titles.get(canonical_id)},
        "reasons": payload.get("refusal_reasons", []),
        "summary": payload.get("summary", {}),
        "evidence": payload.get("evidence", {}),
    }


@router.get("")
async def list_identity_conflicts(db: DB, response: Response):
    response.headers["Cache-Control"] = "no-store"
    snapshots = (
        await db.scalars(
            select(MetadataSnapshot)
            .where(
                MetadataSnapshot.provider == "internal",
                MetadataSnapshot.kind == REVIEW_KIND,
            )
            .order_by(MetadataSnapshot.fetched_at.desc(), MetadataSnapshot.id.desc())
            .limit(500)
        )
    ).all()
    active = [
        row for row in snapshots
        if (row.coverage or {}).get("status") not in {"dismissed", "applied"}
    ]
    return {"conflicts": [await _view(db, row) for row in active]}


@router.post("/{conflict_id}/evaluate")
async def evaluate_identity_conflict(conflict_id: int, db: DB, response: Response):
    response.headers["Cache-Control"] = "no-store"
    snapshot = await _snapshot_or_404(db, conflict_id)
    duplicate_id, canonical_id = _ids(snapshot)
    result = await evaluate_relink(db, duplicate_id, canonical_id)
    payload = dict(snapshot.payload or {})
    payload["latest_evaluation"] = result
    snapshot.payload = payload
    snapshot.coverage = {**(snapshot.coverage or {}), "status": "evaluated", "safe": result["safe"]}
    await db.commit()
    return {"id": conflict_id, "evaluation": result}


@router.post("/{conflict_id}/apply")
async def apply_identity_conflict(
    conflict_id: int,
    db: DB,
    admin: Admin,
    response: Response,
    body: RelinkEvidence | None = None,
):
    response.headers["Cache-Control"] = "no-store"
    snapshot = await _snapshot_or_404(db, conflict_id)
    duplicate_id, canonical_id = _ids(snapshot)
    evaluation = await evaluate_relink(db, duplicate_id, canonical_id)
    if not evaluation["safe"]:
        raise HTTPException(status_code=409, detail={"message": "Relink still requires review", "evaluation": evaluation})
    evidence = {"admin_id": admin.id, **(body.model_dump(exclude_none=True) if body else {})}
    result = await apply_relink(
        db,
        duplicate_id,
        canonical_id,
        reason="admin_identity_conflict_review",
        evidence=evidence,
    )
    if result.get("applied"):
        snapshot.coverage = {**(snapshot.coverage or {}), "status": "applied", "applied_by": admin.id}
        await db.commit()
    else:
        # Keep the durable review snapshot produced by apply_relink when a
        # concurrent change makes a previously safe preview unsafe.
        await db.commit()
        raise HTTPException(status_code=409, detail=result)
    return result


@router.post("/{conflict_id}/dismiss")
async def dismiss_identity_conflict(
    conflict_id: int,
    db: DB,
    admin: Admin,
    response: Response,
    body: RelinkEvidence | None = None,
):
    response.headers["Cache-Control"] = "no-store"
    snapshot = await _snapshot_or_404(db, conflict_id)
    duplicate_id, canonical_id = _ids(snapshot)
    snapshot.coverage = {
        **(snapshot.coverage or {}),
        "status": "dismissed",
        "dismissed_by": admin.id,
    }
    audit_key = f"{duplicate_id}->{canonical_id}:dismiss:{snapshot.id}"
    await _record_snapshot(
        db,
        AUDIT_KIND,
        audit_key,
        None,
        {
            "duplicate_media_id": duplicate_id,
            "canonical_media_id": canonical_id,
            "reason": "admin_identity_conflict_dismissed",
            "admin_id": admin.id,
            "note": body.note if body else None,
        },
        {"applied": False, "dismissed": True},
    )
    await db.commit()
    return {"id": conflict_id, "dismissed": True, "audit_key": audit_key}
