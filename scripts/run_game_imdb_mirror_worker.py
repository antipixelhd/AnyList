"""Run a lease-safe IMDb mapper process for an unattended mirror window."""
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from core.game_imdb_enrichment import GameIMDbEnrichment
from db import AsyncSessionLocal, engine


async def main():
    service = GameIMDbEnrichment(
        AsyncSessionLocal,
        page_budget=max(1, int(os.environ.get('GAME_IMDB_PAGE_BUDGET', '1'))),
    )
    try:
        while True:
            worked = await service.tick()
            if not worked:
                await asyncio.sleep(float(os.environ.get('GAME_IMDB_IDLE_SLEEP', '2')))
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
