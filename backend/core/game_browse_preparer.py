"""VPS-owned preparation of public Games Browse feeds (both local and remote IGDB)."""
import asyncio
import logging
import time
from datetime import date, datetime, timezone

from sqlalchemy import select

from core import game_browse, game_browse_policy, game_browse_read_model
from core.game_release_bundles import original_ids
from db import AsyncSessionLocal
from models.catalogue import CatalogueEntity, CatalogueIdentity

log = logging.getLogger(__name__)
INTERVAL = 60
STARTUP_DELAY = 5
RETRY_DELAYS = (5 * 60, 30 * 60)
CATEGORY_MAX_PAGES = {
    'trending': 20,
    'most_played': 3,
    'sellers': 10,
    'newest': 20,
    'popular': 20,
    # RAWG exposes a continuation for its Metacritic ranking. Keep a useful
    # warm window ready instead of stopping after the first 100 candidates.
    'score': 20,
}
MAX_PAGES = 20
EXTENSION_BLOCK_PAGES = 10
_extension_targets: dict[str, int] = {}
_extension_tasks: set[str] = set()


def _query(category):
    query = {
        'category': category, 'genres': [], 'platforms': [], 'start': None, 'end': None,
        'q': '', 'min_metacritic': 0, 'min_igdb_score': 0, 'timeline': False,
        # Publish a public superset. Viewer policy filters this at delivery.
        'hide_erotic_games': False,
    }
    if category == 'newest':
        today = date.today().isoformat()
        query.update(end=today, released_before=today, policy=game_browse_policy.policy({}, released=True))
    return query


async def _dedupe_canonical(db, rows: list[dict]) -> list[dict]:
    """Attach canonical entity IDs and drop duplicate editions/identities before publishing."""
    if not rows:
        return []
    igdb_ids = [str(row['igdb_id']) for row in rows if row.get('igdb_id') is not None]
    known = dict((await db.execute(
        select(CatalogueIdentity.external_id, CatalogueIdentity.entity_id)
        .join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
        .where(
            CatalogueIdentity.namespace == 'igdb.game',
            CatalogueIdentity.external_id.in_(igdb_ids),
            CatalogueEntity.kind == 'game',
        )
    )).all()) if igdb_ids else {}
    entity_ids = set(known.values())
    bundle_originals = await original_ids(db, entity_ids) if entity_ids else {}
    result: list[dict] = []
    seen_igdb: set[int] = set()
    seen_canonical: set[int] = set()
    for row in rows:
        igdb_id = row.get('igdb_id')
        if igdb_id is None or igdb_id in seen_igdb:
            continue
        entity_id = known.get(str(igdb_id))
        canonical_id = bundle_originals.get(entity_id, entity_id) if entity_id is not None else None
        if canonical_id is not None:
            if canonical_id in seen_canonical:
                continue
            seen_canonical.add(canonical_id)
            row = {**row, 'canonical_id': canonical_id}
        seen_igdb.add(igdb_id)
        result.append(row)
    return result


async def refresh_sections(db) -> bool:
    """Rebuild the single combined main-browse sections document from published category manifests."""
    manifests = await game_browse_read_model.read_all_manifests(db)
    sections = {}
    for category, manifest in manifests.items():
        rows = manifest.get('rows')
        if not isinstance(rows, list):
            rows = await game_browse_read_model.read_page(db, category, 0, manifest.get('generation'))
        if rows:
            sections[category] = {**manifest, 'rows': rows}
    if not sections:
        return False
    return await game_browse_read_model.publish_sections(db, sections)


async def prepare(category: str, max_pages: int | None = None):
    service = game_browse.GameBrowse()
    query = _query(category)
    cursor = None
    rows = []
    source = source_at = None
    partial = False
    target_pages = max_pages or CATEGORY_MAX_PAGES.get(category, MAX_PAGES)
    for _ in range(target_pages):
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
        rows = await _dedupe_canonical(db, rows)
        await game_browse_read_model.publish(db, category, rows, source=source,
                                             source_at=source_at, partial=partial)
        await refresh_sections(db)
        await db.commit()
    return len(rows)


async def _run_extension(category: str, target_pages: int):
    try:
        await prepare(category, max_pages=target_pages)
        log.info('Extended Games Browse %s to %d pages', category, target_pages)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception('Games Browse extension failed for %s', category)
    finally:
        _extension_tasks.discard(category)


def schedule_extension(category: str, current_count: int, *, block_pages: int = EXTENSION_BLOCK_PAGES):
    """Queue one shared read-model extension when a viewer nears its edge.

    The process-local coalescer prevents a scroll burst from launching duplicate
    rebuilds. The published generation remains shared, so the next viewer gets
    the extended pages without repeating provider work.
    """
    if category not in game_browse_read_model.PREPARED_CATEGORIES or current_count < 1:
        return
    current_pages = (current_count + game_browse_read_model.PAGE_SIZE - 1) // game_browse_read_model.PAGE_SIZE
    target_pages = min(current_pages + max(1, block_pages), 208)  # provider browse offsets stop at 10,000
    if target_pages <= _extension_targets.get(category, 0) or category in _extension_tasks:
        return
    _extension_targets[category] = target_pages
    _extension_tasks.add(category)
    asyncio.create_task(_run_extension(category, target_pages))


async def scheduler():
    await asyncio.sleep(STARTUP_DELAY)
    failures = {category: {'attempts': 0, 'next': 0.0}
                for category in game_browse_read_model.CATEGORY_ORDER}
    while True:
        now = time.time()
        any_published = False
        for category in game_browse_read_model.CATEGORY_ORDER:
            state = failures[category]
            if now < state['next']:
                continue
            try:
                async with AsyncSessionLocal() as db:
                    saved = await game_browse_read_model.read_manifest(db, category)
                if saved and isinstance(saved.get('rows'), list) and not game_browse_read_model.due(saved, now):
                    continue
                count = await prepare(category)
                any_published = True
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
        if not any_published:
            try:
                async with AsyncSessionLocal() as db:
                    existing_sections = await game_browse_read_model.read_sections(db)
                    if not existing_sections or game_browse_read_model.due(existing_sections, time.time()):
                        if await refresh_sections(db):
                            await db.commit()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.warning('Games Browse sections refresh failed (%s)', type(error).__name__)
        await asyncio.sleep(INTERVAL)
