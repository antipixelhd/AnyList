"""Publish IGDB to IMDb mapping counters on demand or on a daily schedule."""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

os.environ.setdefault("DATABASE_POOL_SIZE", "2")
os.environ.setdefault("DATABASE_POOL_OVERFLOW", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.game_imdb_enrichment import JOB, now
from db import AsyncSessionLocal, engine
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
from sqlalchemy import func, or_, select


async def read_status() -> dict:
    async with AsyncSessionLocal() as db:
        target = await db.scalar(
            select(func.count()).select_from(CatalogueEntity).where(CatalogueEntity.kind == "game")
        )
        bound = await db.scalar(
            select(func.count())
            .select_from(CatalogueIdentity)
            .join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
            .where(CatalogueEntity.kind == "game", CatalogueIdentity.namespace == "imdb.title")
        )
        # IMDb-side misses are a separate population. Never include these in
        # the count of checked catalogue games.
        no_igdb = await db.scalar(select(func.count()).select_from(MetadataSnapshot).where(
            MetadataSnapshot.provider == "imdb", MetadataSnapshot.kind == "game_igdb_check",
            MetadataSnapshot.coverage["state"].astext == "NO IGDB", MetadataSnapshot.expires_at > now(),
            ~select(CatalogueIdentity.id).where(CatalogueIdentity.namespace == "imdb.title",
                CatalogueIdentity.external_id == MetadataSnapshot.external_id).exists()))
        row = (
            await db.execute(
                select(
                    func.count().filter(MetadataSnapshot.next_attempt_at.is_not(None)).label("queued"),
                    func.count()
                    .filter(
                        or_(
                            MetadataSnapshot.error_code == "identity_conflict",
                            MetadataSnapshot.coverage["state"].astext == "conflict",
                        )
                    )
                    .label("conflicts"),
                    func.count().filter(MetadataSnapshot.coverage["state"].astext == "unmapped").label("unmapped"),
                    func.count().filter(MetadataSnapshot.coverage["state"].astext == "unresolved").label("unresolved"),
                    func.count().filter(MetadataSnapshot.coverage["state"].astext == "excluded").label("excluded"),
                    func.count().filter(MetadataSnapshot.coverage["detail_pending"].as_boolean().is_(True)).label("detail_pending"),
                    func.count().filter(MetadataSnapshot.coverage["principal_generation"].astext.is_not(None)).label("principals_ready"),
                )
                .select_from(MetadataSnapshot)
                .where(MetadataSnapshot.provider == "imdb", MetadataSnapshot.kind == JOB)
            )
        ).one()
    total_target = int(target or 0)
    total_bound = int(bound or 0)
    total_unmapped = int(row.unmapped or 0)
    total_unresolved = int(row.unresolved or 0)
    total_excluded = int(row.excluded or 0)
    total_conflicts = int(row.conflicts or 0)
    total_queued = int(row.queued or 0)
    checked = min(total_target, total_bound + total_unmapped + total_unresolved + total_excluded + total_conflicts)
    return {
        "phase": "scanning" if total_queued else "complete",
        "reason": "igdb_imdb_mapping",
        "updated_at": now().isoformat() + "+00:00",
        "read": checked,
        "staged": checked,
        "target": total_target,
        "pending": total_queued,
        "available": total_bound,
        "unmapped": total_unmapped,
        "no_igdb": int(no_igdb or 0),
        "unresolved": total_unresolved,
        "excluded": total_excluded,
        "conflicts": total_conflicts,
        "detail_pending": int(row.detail_pending or 0),
        "principals_ready": int(row.principals_ready or 0),
    }


async def write_status(path: Path) -> dict:
    payload = await read_status()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    temporary.replace(path)
    return payload


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Compute and publish status once, then exit")
    parser.add_argument(
        "--path",
        default=os.environ.get("MIRROR_STATUS_PATH", "/var/lib/anylist-mirror/worker-status/imdb-mapping.json"),
        help="Destination JSON path",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.environ.get("MIRROR_STATUS_INTERVAL", "86400")),
        help="Loop sleep interval in seconds when not using --once (default: 86400 = daily)",
    )
    args = parser.parse_args()
    path = Path(args.path)
    interval = max(60, args.interval)
    try:
        if args.once:
            payload = await write_status(path)
            print(json.dumps(payload), flush=True)
            return
        while True:
            await write_status(path)
            await asyncio.sleep(interval)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
