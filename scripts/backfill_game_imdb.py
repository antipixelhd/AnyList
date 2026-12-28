"""Enqueue durable IMDb mapping work for eligible unmapped IGDB games in batches."""
import argparse
import asyncio
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

os.environ.setdefault("DATABASE_POOL_SIZE", "4")
os.environ.setdefault("DATABASE_POOL_OVERFLOW", "2")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.enrichment_retry import requested_coverage
from core.game_imdb_enrichment import JOB, now
from core.game_types import CREDIT_CHILDREN, INDEPENDENT
from core.game_work import Priority, job_key
from db import AsyncSessionLocal, engine
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
from models.game_runner import GameWorkDemand
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert

ELIGIBLE_CLASSES = tuple(sorted((INDEPENDENT - {"port"}) | CREDIT_CHILDREN))


async def enqueue(limit: int | None, after: int, status_path: str | None, *, batch_size: int = 2000) -> dict:
    total_read = 0
    total_queued = 0
    cursor = after
    stamp = now()
    demand_until = stamp + timedelta(seconds=30)
    req_cov = requested_coverage(stamp)

    while True:
        take = batch_size if limit is None else min(batch_size, limit - total_read)
        if take <= 0:
            break
        async with AsyncSessionLocal() as db:
            statement = (
                select(CatalogueEntity.id)
                .where(
                    CatalogueEntity.kind == "game",
                    CatalogueEntity.id > cursor,
                    CatalogueEntity.attributes["game_class"].astext.in_(ELIGIBLE_CLASSES),
                    func.coalesce(CatalogueEntity.attributes["mobile_only"].astext, "false") != "true",
                    ~select(CatalogueIdentity.id)
                    .where(
                        CatalogueIdentity.entity_id == CatalogueEntity.id,
                        CatalogueIdentity.namespace == "imdb.title",
                    )
                    .exists(),
                    ~select(MetadataSnapshot.id)
                    .where(
                        MetadataSnapshot.provider == "imdb",
                        MetadataSnapshot.kind == JOB,
                        MetadataSnapshot.entity_id == CatalogueEntity.id,
                        or_(
                            MetadataSnapshot.next_attempt_at.is_not(None),
                            MetadataSnapshot.lease_until > stamp,
                            MetadataSnapshot.expires_at > stamp,
                        ),
                    )
                    .exists(),
                )
                .order_by(CatalogueEntity.id)
                .limit(take)
            )
            ids = list(await db.scalars(statement))
            if not ids:
                break
            cursor = ids[-1]
            total_read += len(ids)

            demand_rows = [
                {
                    "key": job_key("imdb", JOB, work_id),
                    "origin": int(Priority.FINISH),
                    "priority": int(Priority.FINISH),
                    "owner": "system",
                    "active_until": demand_until,
                }
                for work_id in ids
            ]
            demand_stmt = insert(GameWorkDemand).values(demand_rows)
            await db.execute(
                demand_stmt.on_conflict_do_update(
                    index_elements=["key"],
                    set_={
                        "origin": func.least(GameWorkDemand.origin, demand_stmt.excluded.origin),
                        "priority": func.least(GameWorkDemand.priority, demand_stmt.excluded.priority),
                        "active_until": func.greatest(GameWorkDemand.active_until, demand_stmt.excluded.active_until),
                    },
                )
            )

            snap_rows = [
                {
                    "provider": "imdb",
                    "kind": JOB,
                    "external_id": str(work_id),
                    "entity_id": work_id,
                    "next_attempt_at": stamp,
                    "coverage": req_cov,
                }
                for work_id in ids
            ]
            snap_stmt = insert(MetadataSnapshot).values(snap_rows)
            res = await db.execute(
                snap_stmt.on_conflict_do_update(
                    constraint="uq_catalogue_snapshot",
                    set_={
                        "next_attempt_at": stamp,
                        "coverage": MetadataSnapshot.coverage.op("||")(req_cov),
                    },
                    where=(
                        MetadataSnapshot.next_attempt_at.is_(None)
                        & or_(MetadataSnapshot.expires_at.is_(None), MetadataSnapshot.expires_at <= stamp)
                        & or_(MetadataSnapshot.lease_until.is_(None), MetadataSnapshot.lease_until <= stamp)
                    ),
                )
            )
            total_queued += res.rowcount if res.rowcount is not None else len(ids)
            await db.commit()

    result = {
        "phase": "queued",
        "read": total_read,
        "staged": total_queued,
        "target": limit if limit is not None else total_read,
        "pending": total_queued,
        "last_id": cursor,
        "available": 0,
    }
    if status_path:
        Path(status_path).write_text(json.dumps(result), encoding="utf-8")
    return result


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=1000)
    parser.add_argument("--all", action="store_true", help="Enqueue all eligible unmapped games in batches")
    parser.add_argument("--after", type=int, default=0)
    parser.add_argument("--batch-size", type=int, default=2000)
    parser.add_argument("--status-path")
    args = parser.parse_args()
    if not args.all and args.limit < 1:
        raise ValueError("--limit must be positive")
    print(json.dumps(await enqueue(None if args.all else args.limit, args.after, args.status_path, batch_size=max(100, args.batch_size))))
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
