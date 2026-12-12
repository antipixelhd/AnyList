"""Promote mapped games into the independent IMDb detail worker lane."""
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from sqlalchemy import update
from db import AsyncSessionLocal, engine
from models.catalogue import MetadataSnapshot
from core.game_imdb_enrichment import GameIMDbEnrichment, JOB, now


async def promote(limit=100):
    async with AsyncSessionLocal() as db:
        result = await db.execute(update(MetadataSnapshot).where(
            MetadataSnapshot.provider == 'imdb', MetadataSnapshot.kind == JOB,
            MetadataSnapshot.coverage['state'].astext == 'mapped',
            MetadataSnapshot.coverage['detail_pending'].as_boolean().is_(True),
            MetadataSnapshot.next_attempt_at.is_(None),
        ).values(next_attempt_at=now(), coverage=MetadataSnapshot.coverage.op('-')('detail_pending')))
        await db.commit()
        return result.rowcount


async def main():
    service = GameIMDbEnrichment(AsyncSessionLocal, page_budget=1)
    while True:
        await promote()
        worked = await service.tick()
        if not worked:
            await asyncio.sleep(float(os.environ.get('GAME_IMDB_IDLE_SLEEP', '2')))


if __name__ == '__main__':
    asyncio.run(main())
