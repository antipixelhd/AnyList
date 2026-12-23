"""VPS-owned preparation of public Games Browse feeds."""
import asyncio
import logging
import time
from datetime import datetime, timezone

from core import game_browse, game_browse_read_model
from core.local_authority import is_local
from db import AsyncSessionLocal

log = logging.getLogger(__name__)
INTERVAL = 60
RETRY_DELAYS = (5 * 60, 30 * 60)
MAX_PAGES = 250


def _query(category):
    return {
        'category': category, 'genres': [], 'platforms': [], 'start': None, 'end': None,
        'q': '', 'min_metacritic': 0, 'min_igdb_score': 0, 'timeline': False,
        # Publish a public superset. Viewer policy filters this at delivery.
        'hide_erotic_games': False,
    }


async def prepare(category: str):
    service = game_browse.GameBrowse()
    query = _query(category)
    cursor = None
    rows = []
    source = source_at = None
    partial = False
    for _ in range(MAX_PAGES):
        page = await service.page(query, limit=48, cursor=cursor)
        rows.extend(page['rows'])
        source = source or page.get('source')
        source_at = source_at or page.get('source_at')
        partial = partial or bool(page.get('partial') or page.get('coverage_limited'))
        cursor = page.get('cursor')
        if not cursor:
            break
    else:
        partial = True
    if not rows:
        raise RuntimeError(f'empty prepared Games feed: {category}')
    async with AsyncSessionLocal() as db:
        await game_browse_read_model.publish(db, category, rows, source=source,
                                             source_at=source_at, partial=partial)
        await db.commit()
    return len(rows)


async def scheduler():
    if is_local('igdb'):
        while True:
            await asyncio.sleep(INTERVAL)
    failures = {category: {'attempts': 0, 'next': 0.0}
                for category in game_browse_read_model.PREPARED_CATEGORIES}
    while True:
        now = time.time()
        for category in game_browse_read_model.PREPARED_CATEGORIES:
            state = failures[category]
            if now < state['next']:
                continue
            try:
                async with AsyncSessionLocal() as db:
                    saved = await game_browse_read_model.read_manifest(db, category)
                if saved and not game_browse_read_model.due(saved, now):
                    continue
                count = await prepare(category)
                failures[category] = {'attempts': 0, 'next': time.time() + 6 * 60 * 60}
                log.info('Prepared Games Browse %s (%d rows)', category, count)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                state['attempts'] += 1
                if state['attempts'] <= len(RETRY_DELAYS):
                    state['next'] = time.time() + RETRY_DELAYS[state['attempts'] - 1]
                else:
                    state['attempts'] = 0
                    state['next'] = time.time() + 6 * 60 * 60
                log.warning('Games Browse preparation failed for %s, retrying at %s (%s)',
                            category, datetime.fromtimestamp(state['next'], timezone.utc).isoformat(),
                            type(error).__name__)
        await asyncio.sleep(INTERVAL)
