"""Enqueue durable IMDb mapping work for every eligible unmapped IGDB game."""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from sqlalchemy import select

from core.game_imdb_enrichment import request
from db import AsyncSessionLocal, engine
from models.catalogue import CatalogueEntity, CatalogueIdentity


async def enqueue(limit: int, after: int, status_path: str | None) -> dict:
    async with AsyncSessionLocal() as db:
        statement = (
            select(CatalogueEntity.id)
            .where(
                CatalogueEntity.kind == "game",
                CatalogueEntity.id > after,
                ~CatalogueEntity.id.in_(
                    select(CatalogueIdentity.entity_id).where(
                        CatalogueIdentity.namespace == "imdb.title"
                    )
                ),
            )
            .order_by(CatalogueEntity.id)
            .limit(limit)
        )
        ids = list(await db.scalars(statement))
        for work_id in ids:
            await request(db, work_id)
        await db.commit()
    result = {"phase": "queued", "read": len(ids), "staged": len(ids), "target": limit,
              "pending": len(ids), "available": 0}
    if status_path:
        Path(status_path).write_text(json.dumps(result), encoding="utf-8")
    return result


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=1000)
    parser.add_argument("--after", type=int, default=0)
    parser.add_argument("--status-path")
    args = parser.parse_args()
    if args.limit < 1:
        raise ValueError("--limit must be positive")
    print(json.dumps(await enqueue(args.limit, args.after, args.status_path)))
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
