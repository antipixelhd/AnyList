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
MAX_EXTENDED_PAGES = game_browse_read_model.MAX_EXTENDED_PAGES
EXTENSION_BLOCK_PAGES = 10
EXTENSION_FAILURE_COOLDOWN = 30.0
_extension_tasks: dict[str, asyncio.Task] = {}
_extension_cooldowns: dict[str, float] = {}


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
    target_pages = min(max_pages or CATEGORY_MAX_PAGES.get(category, MAX_PAGES), MAX_EXTENDED_PAGES)
    pages_fetched = 0
    exhausted = False
    for _ in range(target_pages):
        page = await service.page(query, limit=48, cursor=cursor)
        pages_fetched += 1
        rows.extend(page['rows'])
        source = source or page.get('source')
        source_at = source_at or page.get('source_at')
        partial = partial or bool(page.get('partial') or page.get('coverage_limited'))
        cursor = page.get('cursor')
        if not cursor:
            exhausted = True
            break
    else:
        partial = True
        if pages_fetched >= MAX_EXTENDED_PAGES:
            exhausted = True
    if not rows:
        raise RuntimeError(f'empty prepared Games feed: {category}')
    async with AsyncSessionLocal() as db:
        rows = await _dedupe_canonical(db, rows)
        await game_browse_read_model.publish(
            db, category, rows, source=source, source_at=source_at, partial=partial,
            next_cursor=None if exhausted else cursor,
            pages_prepared=pages_fetched,
            exhausted=exhausted,
        )
        await refresh_sections(db)
        await db.commit()
    return len(rows)


async def extend(category: str, target_pages: int) -> int:
    """Incrementally append pages to the active generation using its saved cursor.

    Falls back to a fresh `prepare()` only when the manifest lacks a valid
    continuation cursor (for example, legacy manifests or expired 2h cursors).
    """
    target_pages = min(target_pages, MAX_EXTENDED_PAGES)
    async with AsyncSessionLocal() as db:
        manifest = await game_browse_read_model.read_manifest(db, category)
    if not manifest:
        return await prepare(category, max_pages=target_pages)
    if manifest.get('exhausted'):
        return int(manifest.get('count') or 0)
    current_pages = int(manifest.get('pages_prepared') or 0)
    if current_pages <= 0:
        current_count = int(manifest.get('count') or 0)
        current_pages = (current_count + game_browse_read_model.PAGE_SIZE - 1) // game_browse_read_model.PAGE_SIZE
    if current_pages >= target_pages:
        return int(manifest.get('count') or 0)

    generation = manifest.get('generation')
    cursor = manifest.get('next_cursor')
    if not generation or not cursor:
        return await prepare(category, max_pages=target_pages)

    service = game_browse.GameBrowse()
    query = _query(category)
    new_rows: list[dict] = []
    partial = False
    pages_added = 0
    exhausted = False
    needed = target_pages - current_pages
    try:
        for _ in range(needed):
            page = await service.page(query, limit=48, cursor=cursor)
            pages_added += 1
            new_rows.extend(page['rows'])
            partial = partial or bool(page.get('partial') or page.get('coverage_limited'))
            cursor = page.get('cursor')
            if not cursor:
                exhausted = True
                break
        else:
            partial = True
            if current_pages + pages_added >= MAX_EXTENDED_PAGES:
                exhausted = True
    except game_browse.ProviderError as cause:
        if cause.code in {'cursor_expired', 'invalid_cursor'}:
            return await prepare(category, max_pages=target_pages)
        raise

    async with AsyncSessionLocal() as db:
        deduped = await _dedupe_canonical(db, new_rows)
        total = await game_browse_read_model.append_pages(
            db, category, generation, deduped,
            next_cursor=None if exhausted else cursor,
            pages_prepared=current_pages + pages_added,
            exhausted=exhausted,
            partial=partial,
        )
        await db.commit()
    if total <= 0:
        return await prepare(category, max_pages=target_pages)
    return total


async def _run_extension(category: str, target_pages: int):
    try:
        total = await extend(category, target_pages)
        _extension_cooldowns.pop(category, None)
        log.info('Extended Games Browse %s to %d pages (%d rows)', category, target_pages, total)
    except asyncio.CancelledError:
        raise
    except Exception:
        _extension_cooldowns[category] = time.monotonic() + EXTENSION_FAILURE_COOLDOWN
        log.exception('Games Browse extension failed for %s', category)
    finally:
        _extension_tasks.pop(category, None)


def schedule_extension(
    category: str,
    current_count: int,
    *,
    pages_prepared: int | None = None,
    exhausted: bool = False,
    block_pages: int = EXTENSION_BLOCK_PAGES,
) -> asyncio.Task | None:
    """Queue one shared read-model extension when a viewer nears its edge.

    Returns the coalesced in-flight Task so callers at the very edge can await
    it without launching duplicate provider work.
    """
    if category not in game_browse_read_model.PREPARED_CATEGORIES or current_count < 1 or exhausted:
        return None
    current_pages = (
        int(pages_prepared) if pages_prepared is not None and pages_prepared > 0
        else (current_count + game_browse_read_model.PAGE_SIZE - 1) // game_browse_read_model.PAGE_SIZE
    )
    if current_pages >= MAX_EXTENDED_PAGES:
        return None
    existing = _extension_tasks.get(category)
    if existing and not existing.done():
        return existing
    if time.monotonic() < _extension_cooldowns.get(category, 0.0):
        return None
    base_pages = max(current_pages, CATEGORY_MAX_PAGES.get(category, MAX_PAGES))
    target_pages = min(base_pages + max(1, block_pages) if current_pages >= base_pages else base_pages, MAX_EXTENDED_PAGES)
    if target_pages <= current_pages:
        return None
    task = asyncio.create_task(_run_extension(category, target_pages))
    _extension_tasks[category] = task
    return task


async def scheduler():
    await asyncio.sleep(STARTUP_DELAY)
    failures = {category: {'attempts': 0, 'next': 0.0}
                for category in game_browse_read_model.CATEGORY_ORDER}
    while True:
        from core.headroom import headroom_gate
        if not headroom_gate.allows("fast_lane"):
            await asyncio.sleep(60)
            continue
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
                    min_pages = CATEGORY_MAX_PAGES.get(category, MAX_PAGES)
                    saved_pages = int(saved.get('pages_prepared') or 0) or (
                        (int(saved.get('count') or len(saved['rows'])) + game_browse_read_model.PAGE_SIZE - 1)
                        // game_browse_read_model.PAGE_SIZE
                    )
                    if saved.get('exhausted') or saved_pages >= min_pages:
                        continue
                    count = await extend(category, min_pages)
                    any_published = True
                    failures[category] = {'attempts': 0, 'next': time.time() + 6 * 60 * 60}
                    log.info('Upgraded Games Browse %s to %d rows', category, count)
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
