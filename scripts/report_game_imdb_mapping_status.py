"""Publish live IGDB to IMDb mapping counters for the mirror dashboard."""
import asyncio
import json
import os
import time
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from sqlalchemy import func, select

from core.game_imdb_enrichment import JOB, now
from db import AsyncSessionLocal, engine
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot


async def read_status() -> dict:
    async with AsyncSessionLocal() as db:
        target = await db.scalar(
            select(func.count()).select_from(CatalogueEntity).where(CatalogueEntity.kind == "game")
        )
        bound = await db.scalar(
            select(func.count()).select_from(CatalogueIdentity).where(
                CatalogueIdentity.namespace == "imdb.title"
            )
        )
        queued = await db.scalar(
            select(func.count()).select_from(MetadataSnapshot).where(
                MetadataSnapshot.provider == "imdb", MetadataSnapshot.kind == JOB,
                MetadataSnapshot.next_attempt_at.is_not(None),
            )
        )
        conflicts = await db.scalar(
            select(func.count()).select_from(MetadataSnapshot).where(
                MetadataSnapshot.provider == "imdb", MetadataSnapshot.kind == JOB,
                MetadataSnapshot.error_code == "identity_conflict",
            )
        )
        complete = await db.scalar(
            select(func.count()).select_from(MetadataSnapshot).where(
                MetadataSnapshot.provider == "imdb", MetadataSnapshot.kind == JOB,
                MetadataSnapshot.coverage["state"].astext == "unmapped",
            )
        )
        detail = await db.scalar(
            select(func.count()).select_from(MetadataSnapshot).where(
                MetadataSnapshot.provider == "imdb", MetadataSnapshot.kind == JOB,
                MetadataSnapshot.coverage["detail_pending"].as_boolean().is_(True),
            )
        )
    return {
        "phase": "scanning" if queued else "complete",
        "reason": "igdb_imdb_mapping",
        "updated_at": now().isoformat() + "+00:00",
        "read": int(target or 0), "staged": int(bound or 0), "target": int(target or 0),
        "pending": int(queued or 0), "available": int(bound or 0),
        "unmapped": int(complete or 0), "conflicts": int(conflicts or 0),
        "detail_pending": int(detail or 0),
    }


async def main() -> None:
    path = Path(os.environ.get("MIRROR_STATUS_PATH", "/var/lib/anylist-mirror/worker-status/imdb-mapping.json"))
    interval = max(5, int(os.environ.get("MIRROR_STATUS_INTERVAL", "15")))
    while True:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(await read_status()), encoding="utf-8")
        temporary.replace(path)
        await asyncio.sleep(interval)


if __name__ == "__main__":
    asyncio.run(main())
