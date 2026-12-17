"""Keep focused public evidence indexed without bulk network work on startup."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import sys


async def _run_script(script: Path, *args: str, timeout: float = 3600) -> bool:
    process = None
    try:
        process = await asyncio.create_subprocess_exec(sys.executable, str(script), *args)
        async with asyncio.timeout(timeout):
            return await process.wait() == 0
    except asyncio.CancelledError:
        raise
    except (OSError, TimeoutError):
        return False
    finally:
        if process and process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            await process.wait()


async def imdb_scheduler():
    scripts_dir = Path(__file__).resolve().parents[2] / 'scripts'
    import_script = scripts_dir / 'import_game_mapping_index.py'
    principals_script = scripts_dir / 'run_game_imdb_detail_worker.py'
    await asyncio.sleep(60)
    while True:
        delay = 3600
        if not await _run_script(import_script, '--refresh-imdb', timeout=3600):
            logging.getLogger(__name__).warning('IMDb dataset refresh failed; previous snapshot retained')
        else:
            if not await _run_script(principals_script, '--principals-only', '--once', timeout=1800):
                logging.getLogger(__name__).warning('IMDb local principals refresh after dataset update failed')
            stamp = datetime.now(timezone.utc)
            tomorrow = (stamp + timedelta(days=1)).replace(hour=3, minute=0, second=0, microsecond=0)
            delay = (tomorrow - stamp).total_seconds()
        await asyncio.sleep(delay)


async def scheduler():
    # Development preview databases are cloned from beta. One bulk download
    # per server is enough for the beta slots sharing this host.
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(refresh_wikidata_index())
        if os.environ.get('PREVIEW_SLOT') == 'beta':
            tasks.create_task(imdb_scheduler())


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
