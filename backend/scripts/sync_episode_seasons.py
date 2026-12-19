"""Resume the supported TMDB season archive and replay completed days of changes."""

import argparse
import asyncio
import logging
from datetime import datetime, timezone, timedelta

import httpx
from sqlalchemy import select, text

from core import settings_store, tmdb
from core.season_archive import (CURSOR, INDEX, SEASON, Snapshot, lookup, manifest,
                                 publish, season_record)
from db import AsyncSessionLocal as sessions, engine
from core.season_progress import SeasonProgress

log = logging.getLogger(__name__)


def changed_numbers(history, before, after):
    """Include both sides of renumbers, including edits with unchanged episode counts."""
    numbers = {n for n in after if before.get(n) != after[n]}
    by_id = {v: k for k, v in after.items()}
    for change in history['changes']:
        if change['key'] not in ('season', 'episode', 'episode_still', 'season_regular'):
            continue
        for item in change['items']:
            for field in ('value', 'original_value'):
                value = item.get(field)
                if isinstance(value, dict):
                    number = by_id.get(value.get('season_id'), value.get('season_number'))
                    if number in after:
                        numbers.add(number)
    return numbers


def entry(kind, native, data):
    return dict(provider='tmdb', kind=kind, external_id=str(native), payload=data,
                coverage={}, fetched_at=datetime.now(timezone.utc).replace(tzinfo=None))


class Sync:
    def __init__(self, key, rate, progress=None):
        self.progress = progress
        self.key = key
        self.interval = 1 / rate
        self.ready = 0
        self.saved = self.failed = 0

    async def request(self, method, *args, **kwargs):
        loop = asyncio.get_running_loop()
        start = max(loop.time(), self.ready)
        self.ready = start + self.interval
        await asyncio.sleep(max(0, start - loop.time()))
        try:
            return await method(*args, api_key=self.key, **kwargs)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                self.ready = max(self.ready, loop.time() + 60)
            raise

    async def season(self, native, number, identity, day=None):
        data = await self.request(tmdb.get_season, native, number, cache_ttl=None)
        return season_record(native, number, identity, data, day)

    async def reconcile_missing(self, native, missing):
        """Confirm season 404s against a fresh parent before overriding the archive manifest."""
        try:
            show = await self.request(tmdb.get_show_light, native, cache_ttl=None)
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 404:
                raise
            header = {'seasons': [], 'adult': False, 'unavailable': True}
        else:
            if show.get('id') != native or type(show.get('adult')) is not bool:
                raise ValueError('Invalid series')
            current = manifest(show)
            header = {'seasons': [{'season_number': n, 'id': v} for n, v in current.items()],
                      'adult': show['adult']}
        async with sessions.begin() as db:
            await publish(db, [entry(INDEX, native, header)])
        active = manifest(header)
        return sum(active.get(n) == identity for n, identity in missing) if not header['adult'] else 0

    async def backfill(self):
        cursor = 0
        while True:
            async with sessions() as db:
                page = (await db.execute(select(Snapshot.id, Snapshot.external_id, Snapshot.payload['seasons'],
                                               Snapshot.fetched_at)
                    .where(Snapshot.provider == 'tmdb', Snapshot.kind == 'series', Snapshot.entity_id.is_not(None),
                           Snapshot.payload['adult'].as_boolean().is_(False), Snapshot.id > cursor)
                    .order_by(Snapshot.id).limit(200))).all()
                if not page:
                    break
                cursor = page[-1][0]
                dates = {row[1]: row[3] for row in page}
                overrides = {key: data for key, data, stamp in await db.execute(
                    select(Snapshot.external_id, Snapshot.payload, Snapshot.fetched_at)
                    .where(*lookup(INDEX, list(dates)))) if not dates[key] or stamp >= dates[key]}
                targets = {}
                for _, key, seasons, _ in page:
                    if not key.isdecimal() or not isinstance(seasons, list):
                        continue
                    header = overrides.get(key, {'seasons': seasons})
                    if not header.get('adult'):
                        for n, identity in manifest(header).items():
                            targets[f'{key}:{n}'] = (int(key), n, identity)
                for key, identity in await db.execute(select(Snapshot.external_id, Snapshot.coverage['id'])
                                                      .where(*lookup(SEASON, list(targets)))):
                    if targets[key][2] == identity:
                        del targets[key]
            pending = list(targets.values())
            # Keep slower responses from stalling the whole page. Flush a bounded
            # batch of completed seasons at a time, independent of request order.
            missing = {}
            queue = iter(pending)
            running = {}
            records = []
            while True:
                while len(running) < 16 and (args := next(queue, None)):
                    running[asyncio.create_task(self.season(*args))] = args
                if not running:
                    break
                done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    args = running.pop(task)
                    try:
                        records.append(task.result())
                    except Exception as result:
                        if isinstance(result, httpx.HTTPStatusError) and result.response.status_code == 404:
                            missing.setdefault(args[0], []).append(args[1:])
                        else:
                            self.failed += 1
                            log.warning('Deferred %s (%s)', args, type(result).__name__)
                if running and len(records) < 12:
                    continue
                async with sessions.begin() as db:
                    await publish(db, records)
                self.saved += len(records)
                if self.progress:
                    self.progress.committed(records, self.failed)
                records = []
            for native, pairs in missing.items():
                try:
                    deferred = await self.reconcile_missing(native, pairs)
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
                    log.warning('Parent check failed for %s (%s)', native, type(error).__name__)
                    deferred = len(pairs)
                self.failed += deferred
                log.info('Series %s: retired %d, deferred %d', native, len(pairs) - deferred, deferred)
            if pending:
                log.info('Series cursor %d, saved %d, deferred %d', cursor, self.saved, self.failed)

    async def changed_series(self, native, first, last):
        key = str(native)
        async with sessions() as db:
            seasons = await db.scalar(select(Snapshot.payload['seasons']).where(*lookup('series', [key]),
                Snapshot.entity_id.is_not(None), Snapshot.payload['adult'].as_boolean().is_(False)))
            if seasons is None:
                return
            old = await db.scalar(select(Snapshot.payload).where(*lookup(INDEX, [key])))
        history = await self.request(tmdb.series_change_history, native, first, last)
        relevant = ('season', 'episode', 'episode_still', 'season_regular', 'adult')
        if not (old or {}).get('unavailable') and not any(c['key'] in relevant for c in history['changes']):
            return
        show = await self.request(tmdb.get_show_light, native, cache_ttl=None)
        if show.get('id') != native or type(show.get('adult')) is not bool:
            raise ValueError('Invalid series')
        after = manifest(show)
        before = manifest(old or {'seasons': seasons})
        numbers = changed_numbers(history, before, after)
        header = {'seasons': [{'season_number': n, 'id': v} for n, v in after.items()], 'adult': show['adult']}
        if not show['adult']:
            async with sessions() as db:
                done = set(await db.scalars(select(Snapshot.external_id).where(
                    *lookup(SEASON, [f'{native}:{n}' for n in numbers]), Snapshot.coverage['day'].astext == first)))
            for n in sorted(numbers):
                if f'{native}:{n}' not in done:
                    record = await self.season(native, n, after[n], first)
                    async with sessions.begin() as db:
                        await publish(db, [record])
        async with sessions.begin() as db:
            await publish(db, [entry(INDEX, native, header)])

    async def changes(self):
        today = datetime.now(timezone.utc).replace(tzinfo=None).date()
        async with sessions() as db:
            state = await db.scalar(select(Snapshot.payload).where(*lookup(CURSOR, ['daily'])))
        first = (state or {}).get('day', (today - timedelta(days=1)).isoformat())
        page = (state or {}).get('page', 1)
        while first < today.isoformat():
            last = (datetime.fromisoformat(first).date() + timedelta(days=1)).isoformat()
            result = await self.request(tmdb.series_change_page, first, page)
            if result['page'] != page or not isinstance(result['results'], list):
                raise ValueError('Incomplete series change page')
            for item in result['results']:
                try:
                    await self.changed_series(item['id'], first, last)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 404:
                        raise
                    await self.reconcile_missing(item['id'], [])
            if page >= result['total_pages']:
                first, page = last, 1
            else:
                page += 1
            async with sessions.begin() as db:
                await publish(db, [entry(CURSOR, 'daily', {'day': first, 'page': page})])
            if self.progress:
                self.progress.emit('catching_up')


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True)
    parser.add_argument('--status-path')
    parser.add_argument('--rate', type=int, choices=range(1, 39), default=24)
    args = parser.parse_args()
    async with engine.connect() as lock:
        if await lock.scalar(text('select current_database()')) != args.database:
            raise SystemExit('Wrong database')
        if not await lock.scalar(text('select pg_try_advisory_lock(724164, 17)')):
            raise SystemExit('Season sync already active')
        await lock.commit()
        async with sessions() as db:
            key = settings_store.get_server_tmdb_key(await settings_store.get_global_settings(db))
        if not key:
            raise SystemExit('No server TMDB key')
        progress = SeasonProgress(args.status_path) if args.status_path else None
        worker = Sync(key, args.rate, progress)
        if progress:
            await progress.reconcile(sessions)
            progress.emit('catching_up', force=True)
        await worker.changes()
        if progress:
            await progress.reconcile(sessions)
            progress.emit('scanning', force=True)
        await worker.backfill()
        await worker.changes()
        if progress:
            await progress.reconcile(sessions)
            progress.emit('complete', worker.failed, force=True)
        log.info('Finished, saved %d, deferred %d', worker.saved, worker.failed)


if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING)
    log.setLevel(logging.INFO)
    asyncio.run(main())

