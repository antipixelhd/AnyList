"""Keep focused public evidence indexed without bulk network work on startup."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import sys


async def imdb_scheduler():
    script = Path(__file__).resolve().parents[2] / 'scripts' / 'import_game_mapping_index.py'
    await asyncio.sleep(60)
    while True:
        process = None
        delay = 3600
        try:
            process = await asyncio.create_subprocess_exec(sys.executable, str(script), '--refresh-imdb')
            async with asyncio.timeout(3600):
                if await process.wait() != 0:
                    logging.getLogger(__name__).warning('IMDb dataset refresh failed; previous snapshot retained')
                else:
                    stamp = datetime.now(timezone.utc)
                    tomorrow = (stamp + timedelta(days=1)).replace(hour=3, minute=0, second=0, microsecond=0)
                    delay = (tomorrow - stamp).total_seconds()
        except asyncio.CancelledError:
            raise
        except (OSError, TimeoutError):
            logging.getLogger(__name__).warning('IMDb dataset refresh could not finish; previous snapshot retained')
        finally:
            if process and process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                await process.wait()
        await asyncio.sleep(delay)


async def scheduler():
    # Development preview databases are cloned from beta. One bulk download
    # per server is enough for the beta slots sharing this host.
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(refresh_wikidata_index())
        tasks.create_task(mapping_status_reporter())
        if os.environ.get('PREVIEW_SLOT') == 'beta':
            tasks.create_task(imdb_scheduler())


async def mapping_status_reporter():
    """Keep the mirror dashboard informed about durable IMDb mapping work."""
    if os.environ.get('PREVIEW_SLOT') != 'beta':
        return
    import json
    from pathlib import Path
    from sqlalchemy import func, or_, select
    from db import AsyncSessionLocal
    from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
    from core.game_imdb_enrichment import JOB, now
    path = Path(os.environ.get('MIRROR_STATUS_PATH', '/tmp/anylist-game-imdb-status.json'))
    while True:
        try:
            async with AsyncSessionLocal() as db:
                target = await db.scalar(select(func.count()).select_from(CatalogueEntity).where(CatalogueEntity.kind == 'game'))
                bound = await db.scalar(
                    select(func.count())
                    .select_from(CatalogueIdentity)
                    .join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
                    .where(CatalogueEntity.kind == 'game', CatalogueIdentity.namespace == 'imdb.title')
                )
                pending = await db.scalar(select(func.count()).select_from(MetadataSnapshot).where(
                    MetadataSnapshot.provider == 'imdb', MetadataSnapshot.kind == JOB,
                    MetadataSnapshot.next_attempt_at.is_not(None)))
                conflicts = await db.scalar(select(func.count()).select_from(MetadataSnapshot).where(
                    MetadataSnapshot.provider == 'imdb', MetadataSnapshot.kind == JOB,
                    or_(MetadataSnapshot.error_code == 'identity_conflict',
                        MetadataSnapshot.coverage['state'].astext == 'conflict')))
                detail = await db.scalar(select(func.count()).select_from(MetadataSnapshot).where(
                    MetadataSnapshot.provider == 'imdb', MetadataSnapshot.kind == JOB,
                    MetadataSnapshot.coverage['detail_pending'].as_boolean().is_(True)))
            payload = {'phase': 'scanning' if pending else 'complete', 'reason': 'igdb_imdb_mapping',
                'updated_at': now().isoformat() + '+00:00', 'read': int(target or 0),
                'staged': int(bound or 0), 'target': int(target or 0), 'pending': int(pending or 0),
                'available': int(bound or 0), 'conflicts': int(conflicts or 0),
                'detail_pending': int(detail or 0)}
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(payload), encoding='utf-8')
            temporary.replace(path)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).warning('IMDb mapping status report failed')
        await asyncio.sleep(15)


async def refresh_wikidata_index():
    from db import AsyncSessionLocal
    from core.game_mapping_import import refresh_cached_wikidata
    await asyncio.sleep(60)
    while True:
        try:
            from core.game_mapping_lifecycle import invalidate
            async with AsyncSessionLocal() as db:
                from core import catalogue
                await catalogue.write_lock(db)
                await invalidate(db,outdated=True);await db.commit()
            await refresh_cached_wikidata(AsyncSessionLocal)
        except asyncio.CancelledError:raise
        except Exception:
            logging.getLogger(__name__).warning('Game-reference index refresh failed; previous generation retained')
        await asyncio.sleep(6*3600)
