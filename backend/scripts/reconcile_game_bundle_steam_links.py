"""Refresh IGDB game records so Steam-backed bundle members inherit their app.

The command is idempotent and dry-run by default. Pass ``--apply`` to commit.
Use ``--igdb-id`` for a bounded repair or ``--limit`` for a catalog sweep.
When local IGDB authority is active (or ``--capture`` is given), reads directly
from the local IGDB capture/inbox SQLite databases without live IGDB API calls.
"""
import argparse
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from sqlalchemy import select

from core import catalogue
from core.catalogue_providers import CatalogueProviders, ProviderError
from core.game_edition_sources import local_bundle_links, publish_bundle_sources, steam_store
from core.local_authority import is_local
from db import AsyncSessionLocal, engine
from models.catalogue import CatalogueEntity, CatalogueIdentity

DEFAULT_CAPTURE = Path('/var/lib/anylist-mirror/shared/igdb-capture.sqlite3')
DEFAULT_INBOX = Path('/var/lib/anylist-igdb-inbox/receipts.db')


async def run_local(candidates, *, capture_path, inbox_path, apply, factory=AsyncSessionLocal):
    with closing(sqlite3.connect(capture_path.resolve().as_uri() + '?mode=ro', uri=True)) as capture:
        inbox = (sqlite3.connect(inbox_path.resolve().as_uri() + '?mode=ro', uri=True)
                 if inbox_path and inbox_path.is_file() else None)
        try:
            links = local_bundle_links(capture, inbox, [native for native, _ in candidates])
        finally:
            if inbox is not None:
                inbox.close()

    results = []
    async with factory() as db:
        stats = await publish_bundle_sources(db, links, apply)
        if apply:
            await db.commit()
        else:
            await db.rollback()
    for native, _ in candidates:
        if native in links:
            sources, _ = links[native]
            results.append({'igdb_id': native, 'status': 'linked', 'steam_app_id': sources['steam_app_id'],
                            'steam_bundle_id': sources['steam_bundle_id']})
        else:
            results.append({'igdb_id': native, 'status': 'unchanged'})
    report = {
        'applied': apply,
        'mode': 'local',
        'examined': len(candidates),
        'linked': int(stats.get('bundle_steam_links', 0)),
        'results': results if len(results) <= 50 else results[:50],
    }
    print(json.dumps(report, ensure_ascii=True))
    return report


async def run(args, *, factory=AsyncSessionLocal, providers=None):
    async with factory() as db:
        steam = CatalogueIdentity.__table__.alias('steam')
        query = (select(CatalogueIdentity.external_id, CatalogueEntity.id)
                 .join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
                 .where(CatalogueIdentity.namespace == 'igdb.game', CatalogueEntity.kind == 'game',
                        ~select(steam.c.id).where(steam.c.entity_id == CatalogueEntity.id,
                            steam.c.namespace == 'steam.app').exists())
                 .order_by(CatalogueEntity.id))
        if args.igdb_id:
            query = query.where(CatalogueIdentity.external_id.in_(args.igdb_id))
        if args.limit:
            query = query.limit(args.limit)
        candidates = list((await db.execute(query)).all())

    capture_path = Path(args.capture) if getattr(args, 'capture', None) else (DEFAULT_CAPTURE if is_local('igdb') and DEFAULT_CAPTURE.is_file() else None)
    inbox_path = Path(args.inbox) if getattr(args, 'inbox', None) else (DEFAULT_INBOX if DEFAULT_INBOX.is_file() else None)
    if capture_path is not None and capture_path.is_file() and providers is None:
        return await run_local(candidates, capture_path=capture_path, inbox_path=inbox_path, apply=args.apply, factory=factory)

    providers = providers or CatalogueProviders()
    results = []
    async with factory() as db:
        for native, entity_id in candidates:
            try:
                async with db.begin_nested():
                    document, _ = await providers._detail('igdb', 'game', int(native), primary_only=True)
                    before = await db.get(CatalogueEntity, entity_id)
                    if not before:
                        results.append({'igdb_id': native, 'status': 'missing'})
                        continue
                    _, before_app = await steam_store(db, before)
                    work = await catalogue.ingest_document(db, document, 'igdb')
                    _, after_app = await steam_store(db, work)
                    results.append({'igdb_id': native, 'status': 'linked' if after_app and not before_app else 'unchanged',
                                    **({'steam_app_id': after_app} if after_app else {})})
            except (ProviderError, ValueError) as error:
                results.append({'igdb_id': native, 'status': 'failed', 'reason': str(error)})
        if args.apply:
            await db.commit()
        else:
            await db.rollback()
    report = {'applied': args.apply, 'mode': 'provider', 'examined': len(candidates), 'results': results}
    print(json.dumps(report, ensure_ascii=True))
    return report


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--igdb-id', action='append', default=[])
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--capture', default=None)
    parser.add_argument('--inbox', default=None)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        await run(args)
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
