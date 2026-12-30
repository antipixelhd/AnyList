"""Refresh IGDB game records so Steam-backed bundle members inherit their app.

The command is idempotent and dry-run by default. Pass ``--apply`` to commit.
Use ``--igdb-id`` for a bounded repair or ``--limit`` for a catalog sweep.
"""
import argparse
import asyncio
import json

from sqlalchemy import select

from core import catalogue
from core.catalogue_providers import CatalogueProviders, ProviderError
from db import AsyncSessionLocal, engine
from models.catalogue import CatalogueEntity, CatalogueIdentity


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
                    before_app = await db.scalar(select(CatalogueIdentity.external_id).where(
                        CatalogueIdentity.entity_id == entity_id, CatalogueIdentity.namespace == 'steam.app'))
                    work = await catalogue.ingest_document(db, document, 'igdb')
                    after_app = await db.scalar(select(CatalogueIdentity.external_id).where(
                        CatalogueIdentity.entity_id == work.id, CatalogueIdentity.namespace == 'steam.app'))
                    results.append({'igdb_id': native, 'status': 'linked' if after_app and not before_app else 'unchanged',
                                    **({'steam_app_id': after_app} if after_app else {})})
            except (ProviderError, ValueError) as error:
                results.append({'igdb_id': native, 'status': 'failed', 'reason': str(error)})
        if args.apply:
            await db.commit()
        else:
            await db.rollback()
    report = {'applied': args.apply, 'examined': len(candidates), 'results': results}
    print(json.dumps(report, ensure_ascii=True))
    return report


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--igdb-id', action='append', default=[])
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        await run(args)
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
