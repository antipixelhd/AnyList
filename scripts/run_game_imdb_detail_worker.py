"""Promote mapped games into the independent IMDb detail and local-principals lane."""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

_workers = max(1, int(os.environ.get('GAME_IMDB_WORKERS', '2')))
os.environ.setdefault('DATABASE_POOL_SIZE', str(min(5, _workers + 2)))
os.environ.setdefault('DATABASE_POOL_OVERFLOW', '2')
os.environ.setdefault('GAME_IMDB_DETAIL_ONLY', '1')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from core.game_principal_queue import fetch_principal_references, recover
from core.game_imdb_enrichment import JOB, GameIMDbEnrichment, now
from db import AsyncSessionLocal, engine
from models.catalogue import MetadataSnapshot
from sqlalchemy import select, update


async def promote(limit=100):
    async with AsyncSessionLocal() as db:
        candidates = (
            select(MetadataSnapshot.id)
            .where(
                MetadataSnapshot.provider == 'imdb',
                MetadataSnapshot.kind == JOB,
                MetadataSnapshot.coverage['state'].astext == 'mapped',
                MetadataSnapshot.coverage['detail_pending'].as_boolean().is_(True),
                MetadataSnapshot.next_attempt_at.is_(None),
            )
            .order_by(MetadataSnapshot.id)
            .limit(limit)
        )
        result = await db.execute(
            update(MetadataSnapshot)
            .where(MetadataSnapshot.id.in_(candidates))
            .values(
                next_attempt_at=now(),
                coverage=MetadataSnapshot.coverage.op('-')('detail_pending'),
            )
        )
        await db.commit()
        return result.rowcount


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--principals-only',
        action='store_true',
        default=os.environ.get('GAME_IMDB_PRINCIPALS_ONLY') == '1',
        help='Ingest local IMDb dataset principal credits without live IMDb GraphQL calls',
    )
    parser.add_argument('--once', action='store_true', help='Queue missing local principals for the catalogue worker and exit')
    # Older systemd units supply this flag. Batching belongs to the queue consumer.
    parser.add_argument('--batch-size', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()

    service = GameIMDbEnrichment(
        AsyncSessionLocal,
        page_budget=max(1, int(os.environ.get('GAME_IMDB_PAGE_BUDGET', '1'))),
        mapping_only=False,
        detail_only=True,
    )
    try:
        if args.principals_only:
            # The daily timer repairs missed admissions. The catalogue worker
            # owns publication, including jobs from fresh imports and bindings.
            while True:
                queued = await recover(AsyncSessionLocal)
                print(json.dumps({'phase': 'principals_recovery', 'queued': queued}), flush=True)
                if args.once:
                    return
                # No watermark polling. Each recovery schedules exactly one
                # subsequent check, regardless of binding count or idle wakes.
                await asyncio.sleep(3600)

        while True:
            await promote(max(1, int(os.environ.get('GAME_IMDB_PROMOTE_LIMIT', '100'))))
            worked = await service.tick()
            if not worked:
                await asyncio.sleep(float(os.environ.get('GAME_IMDB_IDLE_SLEEP', '30')))
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
