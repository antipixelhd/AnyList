"""Move legacy game-port memberships to their verified base games.

Older imports could create a list entry for a port even though the game editor
correctly treats the base game as the trackable work. This repair is deliberately
narrow. It only follows an explicit IGDB ``port`` relationship, leaves unrelated
duplicate titles alone, and keeps the newest entry when both rows exist.
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from sqlalchemy import func, select, update

from core.game_artwork import banner_artwork_id, set_banner
from db import AsyncSessionLocal
from models import UserProfileData
from models.catalogue import CatalogueEntity, CatalogueRelationship
from models.games import GameAchievement, GameActivity, GameChildState, GameEntry, GameFavorite


async def repair(*, apply: bool) -> dict:
    changed = moved = removed = skipped = 0
    async with AsyncSessionLocal() as db:
        relationships = (await db.execute(
            select(CatalogueRelationship.source_id, CatalogueRelationship.target_id)
            .join(CatalogueEntity, CatalogueEntity.id == CatalogueRelationship.source_id)
            .where(CatalogueRelationship.relation == 'port', CatalogueEntity.kind == 'game')
        )).all()
        for port_id, base_id in relationships:
            port_entry = await db.scalar(select(GameEntry).where(GameEntry.work_id == port_id).with_for_update())
            if port_entry is None:
                continue
            if await db.scalar(select(GameChildState.id).where(
                    GameChildState.work_id == port_id).limit(1)):
                skipped += 1
                continue
            if await db.scalar(select(GameAchievement.id).where(GameAchievement.work_id == port_id).limit(1)):
                skipped += 1
                continue
            base_entry = await db.scalar(select(GameEntry).where(
                GameEntry.user_id == port_entry.user_id, GameEntry.work_id == base_id).with_for_update())
            action = 'move'
            if base_entry is not None:
                # The canonical row is retained. A fresh detail-page write is
                # newer than the stale port row, so never overwrite it here.
                action = 'remove'
                if (port_entry.updated_at or 0) > (base_entry.updated_at or 0):
                    for field in ('status', 'score', 'notes', 'start_date', 'finish_date',
                                  'total_seconds', 'completion_seconds', 'completion_observed_at',
                                  'completion_source', 'replay_count', 'achievement_mode',
                                  'achievement_count', 'achievement_percentage'):
                        setattr(base_entry, field, getattr(port_entry, field))
                    base_entry.revision = max(base_entry.revision, port_entry.revision) + 1
                await db.delete(port_entry)
                removed += 1
            else:
                port_entry.work_id = base_id
                moved += 1
            await db.execute(update(GameActivity).where(
                GameActivity.user_id == port_entry.user_id,
                GameActivity.work_id == port_id).values(work_id=base_id))
            favorite = await db.get(GameFavorite, (port_entry.user_id, port_id))
            if favorite is not None:
                if await db.get(GameFavorite, (port_entry.user_id, base_id)) is None:
                    if favorite.position is not None and await db.scalar(select(GameFavorite.work_id).where(
                            GameFavorite.user_id == favorite.user_id,
                            GameFavorite.position == favorite.position,
                            GameFavorite.work_id != port_id).with_for_update()):
                        favorite.position = (await db.scalar(select(func.max(GameFavorite.position)).where(
                            GameFavorite.user_id == favorite.user_id))) + 1
                    favorite.work_id = base_id
                else:
                    await db.delete(favorite)
            profile = await db.scalar(select(UserProfileData).where(
                UserProfileData.user_id == port_entry.user_id).with_for_update())
            if profile and str(port_id) in (profile.game_banners or {}):
                banners = profile.game_banners
                if str(base_id) not in banners:
                    artwork = banner_artwork_id(banners, port_id)
                    banners = set_banner(banners, base_id, banners[str(port_id)], artwork)
                profile.game_banners = set_banner(banners, port_id, None)
            changed += 1
        if apply:
            await db.commit()
        else:
            await db.rollback()
    return {'changed': changed, 'moved': moved, 'removed': removed, 'skipped': skipped, 'applied': apply}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    print(asyncio.run(repair(apply=args.apply)))


if __name__ == '__main__':
    main()
