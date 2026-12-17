"""Promote mapped games into the independent IMDb detail and local-principals lane."""
import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path

_workers = max(1, int(os.environ.get('GAME_IMDB_WORKERS', '2')))
os.environ.setdefault('DATABASE_POOL_SIZE', str(min(5, _workers + 2)))
os.environ.setdefault('DATABASE_POOL_OVERFLOW', '2')
os.environ.setdefault('GAME_IMDB_DETAIL_ONLY', '1')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from core import catalogue
from core.game_imdb_enrichment import JOB, GameIMDbEnrichment, now
from db import AsyncSessionLocal, engine
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
from models.game_mapping import GameMappingGeneration
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert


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


LOOKUP_CHUNK_SIZE = 100


async def fetch_principal_references(sessions, title_ids, *, generation: str, chunk_size: int = LOOKUP_CHUNK_SIZE) -> dict[str, dict]:
    """Batch-fetch IMDb principal references in chunks <= 100 to stay below lookup()'s 101-row limit."""
    from core.game_mapping_index import lookup

    unique_ids = sorted(set(title_ids))
    step = max(1, min(LOOKUP_CHUNK_SIZE, int(chunk_size)))
    refs_by_title: dict[str, dict] = {}
    for offset in range(0, len(unique_ids), step):
        chunk = set(unique_ids[offset:offset + step])
        refs_list = await lookup(
            sessions,
            'imdb',
            natives=chunk,
            include_principals=True,
        )
        for row in refs_list:
            if row.get('generation') == generation:
                refs_by_title[row['native']] = row
    return refs_by_title


async def publish_local_principals_batch(service: GameIMDbEnrichment, *, limit: int = 200) -> int:
    """Ingest local IMDb dataset principal credits for bound games with zero HTTP calls."""
    async with AsyncSessionLocal() as db:
        generation = await db.scalar(
            select(GameMappingGeneration.id).where(
                GameMappingGeneration.source == 'imdb',
                GameMappingGeneration.active.is_(True),
                GameMappingGeneration.coverage['principal_credits'].as_boolean().is_(True),
            )
        )
        if not generation:
            return 0
        rows = (
            await db.execute(
                select(
                    CatalogueIdentity.entity_id,
                    CatalogueIdentity.external_id,
                    CatalogueIdentity.evidence['evidence_revision'].astext,
                )
                .join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
                .outerjoin(
                    MetadataSnapshot,
                    (MetadataSnapshot.provider == 'imdb')
                    & (MetadataSnapshot.kind == JOB)
                    & (MetadataSnapshot.external_id == func.cast(CatalogueIdentity.entity_id, MetadataSnapshot.external_id.type)),
                )
                .where(
                    CatalogueEntity.kind == 'game',
                    CatalogueIdentity.namespace == 'imdb.title',
                    func.coalesce(CatalogueIdentity.evidence['mapping_state'].astext, 'active') == 'active',
                    func.coalesce(MetadataSnapshot.coverage['principal_generation'].astext, '') != generation,
                    or_(MetadataSnapshot.lease_until.is_(None), MetadataSnapshot.lease_until <= now()),
                )
                .order_by(CatalogueIdentity.entity_id)
                .limit(limit)
            )
        ).all()
    if not rows:
        return 0
    refs_by_title = await fetch_principal_references(
        AsyncSessionLocal,
        [title_id for _, title_id, _ in rows],
        generation=generation,
    )
    processed = 0
    for work_id, title_id, binding_revision in rows:
        token = uuid.uuid4().hex
        claimed = False
        ref = refs_by_title.get(title_id)
        try:
            async with AsyncSessionLocal() as db:
                stamp = now()
                await db.execute(
                    insert(MetadataSnapshot)
                    .values(
                        provider='imdb',
                        kind=JOB,
                        external_id=str(work_id),
                        entity_id=work_id,
                        payload={'state': 'mapped', 'complete': True, 'title_id': title_id},
                        coverage={'state': 'mapped', 'mapping_complete': True},
                        fetched_at=stamp,
                    )
                    .on_conflict_do_nothing(constraint='uq_catalogue_snapshot')
                )
                snap = await db.scalar(
                    select(MetadataSnapshot)
                    .where(
                        MetadataSnapshot.provider == 'imdb',
                        MetadataSnapshot.kind == JOB,
                        MetadataSnapshot.external_id == str(work_id),
                    )
                    .with_for_update(skip_locked=True)
                )
                if (
                    snap is None
                    or (snap.coverage or {}).get('principal_generation') == generation
                    or (snap.lease_until is not None and snap.lease_until > stamp)
                ):
                    await db.rollback()
                    continue
                if ref is None:
                    snap.lease_token = None
                    snap.lease_until = None
                    snap.coverage = {**(snap.coverage or {}), 'principal_generation': generation}
                    await db.commit()
                    processed += 1
                    continue
                snap.lease_token = token
                snap.lease_until = stamp + timedelta(minutes=2)
                await db.commit()
                claimed = True
            await service.publish_principals(
                work_id,
                token,
                title_id,
                binding_revision,
                reference=ref,
                release_lease=True,
            )
            processed += 1
        except catalogue.IdentityConflict:
            if not claimed:
                continue
            async with AsyncSessionLocal() as db:
                await db.execute(
                    update(MetadataSnapshot)
                    .where(
                        MetadataSnapshot.provider == 'imdb',
                        MetadataSnapshot.kind == JOB,
                        MetadataSnapshot.external_id == str(work_id),
                        MetadataSnapshot.lease_token == token,
                    )
                    .values(
                        lease_token=None,
                        lease_until=None,
                        coverage=MetadataSnapshot.coverage.op('||')({'principal_generation': generation}),
                    )
                )
                await db.commit()
    return processed


async def principals_watermark() -> tuple[str | None, int]:
    """Cheap index-only check for active IMDb generation and imdb.title binding count."""
    async with AsyncSessionLocal() as db:
        generation = await db.scalar(
            select(GameMappingGeneration.id).where(
                GameMappingGeneration.source == 'imdb',
                GameMappingGeneration.active.is_(True),
                GameMappingGeneration.coverage['principal_credits'].as_boolean().is_(True),
            )
        )
        if not generation:
            return None, 0
        # Uses index-only scan on uq_catalogue_identity (namespace, external_id).
        bound_count = await db.scalar(
            select(func.count())
            .select_from(CatalogueIdentity)
            .where(CatalogueIdentity.namespace == 'imdb.title')
        )
        return generation, int(bound_count or 0)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--principals-only',
        action='store_true',
        default=os.environ.get('GAME_IMDB_PRINCIPALS_ONLY') == '1',
        help='Ingest local IMDb dataset principal credits without live IMDb GraphQL calls',
    )
    parser.add_argument('--once', action='store_true', help='Drain available local principals and exit')
    parser.add_argument('--batch-size', type=int, default=200)
    args = parser.parse_args()

    service = GameIMDbEnrichment(
        AsyncSessionLocal,
        page_budget=max(1, int(os.environ.get('GAME_IMDB_PAGE_BUDGET', '1'))),
        mapping_only=False,
        detail_only=True,
    )
    try:
        if args.principals_only:
            total = 0
            drained_mark = None
            next_full_check = 0.0
            idle_sleep = max(30.0, float(os.environ.get('GAME_IMDB_IDLE_SLEEP', '300')))
            while True:
                mark = await principals_watermark()
                if mark[0] is None:
                    count = 0
                elif drained_mark == mark and time.monotonic() < next_full_check:
                    count = 0
                else:
                    count = await publish_local_principals_batch(service, limit=max(10, args.batch_size))
                total += count
                if count:
                    drained_mark = None
                    print(json.dumps({'phase': 'principals_batch', 'batch': count, 'total': total}), flush=True)
                    continue
                if args.once:
                    print(json.dumps({'phase': 'principals_complete', 'total': total}), flush=True)
                    return
                drained_mark = mark
                next_full_check = time.monotonic() + 3600.0
                await asyncio.sleep(idle_sleep)

        while True:
            await promote(max(1, int(os.environ.get('GAME_IMDB_PROMOTE_LIMIT', '100'))))
            worked = await service.tick()
            if not worked:
                await asyncio.sleep(float(os.environ.get('GAME_IMDB_IDLE_SLEEP', '30')))
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
