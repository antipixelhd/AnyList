"""Explicit Steam companion-app folding and exclusion policy.

Some Steam applications are launchers or mod loaders whose playtime belongs to
another game in AnyList. Keep this policy centralized so every Steam surface
uses the same app identity and never creates a visible standalone entry.
"""
from __future__ import annotations

from sqlalchemy import delete, select

from models.catalogue import CatalogueIdentity
from models.games import GameAchievementUnlock, GameChildState, GameEntry

# Steam app IDs are strings throughout the ingestion and checkpoint layers.
COMPANION_TARGETS: dict[str, str] = {'1281930': '105600'}
EXCLUDED_APPS = frozenset(COMPANION_TARGETS)


def companion_target(app: str) -> str | None:
    return COMPANION_TARGETS.get(str(app))


def is_excluded(app: str) -> bool:
    return str(app) in EXCLUDED_APPS


def fold_library(library: list[dict]) -> list[dict]:
    """Hide companion apps and add their playtime to an owned target."""
    rows = {str(row['app_id']): dict(row) for row in library if not is_excluded(row.get('app_id', ''))}
    for companion, target in COMPANION_TARGETS.items():
        source = next((dict(row) for row in library if str(row.get('app_id')) == companion), None)
        destination = rows.get(target)
        if source is None or destination is None:
            continue
        destination['playtime_minutes'] = int(destination.get('playtime_minutes') or 0) + int(source.get('playtime_minutes') or 0)
        source_last = source.get('last_played')
        target_last = destination.get('last_played')
        if isinstance(source_last, int) and (not isinstance(target_last, int) or source_last > target_last):
            destination['last_played'] = source_last
    return [rows[str(row['app_id'])] for row in library if str(row.get('app_id')) in rows]


def fold_wishlist(wishlist: list[dict]) -> list[dict]:
    return [row for row in wishlist if not is_excluded(row.get('app_id', ''))]


def _sum_counter(left: dict | None, right: dict | None, key: str) -> int | None:
    values = [item.get(key) for item in (left or {}, right or {}) if isinstance(item.get(key), int)]
    return sum(values) if values else None


async def reconcile_state(db, state) -> bool:
    """Fold legacy imported companion checkpoints into their target app.

    This runs under the Steam owner lock before recurring reconciliation. It is
    idempotent because the companion checkpoint and selection are removed after
    their counters have been transferred once.
    """
    checkpoints = {str(app): dict(value or {}) for app, value in (state.checkpoints or {}).items()}
    selection = [str(app) for app in state.selection or []]
    known_apps = [str(app) for app in state.known_apps or [] if not is_excluded(app)]
    changed = False
    for companion, target in COMPANION_TARGETS.items():
        source_cp = checkpoints.get(companion)
        if source_cp is None and companion not in selection:
            continue
        destination_cp = checkpoints.get(target)
        target_work = destination_cp.get('work_id') if destination_cp else None
        if target_work is None:
            target_identity = await db.scalar(select(CatalogueIdentity).where(
                CatalogueIdentity.namespace == 'steam.app', CatalogueIdentity.external_id == target))
            target_work = target_identity.entity_id if target_identity else None
        source_work = source_cp.get('work_id') if source_cp else None
        if source_work and target_work and source_work != target_work:
            await _merge_entries(db, state.user_id, source_work, target_work)
        elif source_work and target_work is None:
            await _remove_entry(db, state.user_id, source_work)
        if source_cp:
            merged = dict(destination_cp or source_cp)
            if destination_cp:
                for key in ('playtime_minutes', 'observed_playtime_minutes'):
                    value = _sum_counter(destination_cp, source_cp, key)
                    if value is not None:
                        merged[key] = value
                source_last = source_cp.get('last_played')
                if isinstance(source_last, int) and source_last > (merged.get('last_played') or 0):
                    merged['last_played'] = source_last
            merged['work_id'] = target_work or merged.get('work_id')
            checkpoints[target] = merged
        checkpoints.pop(companion, None)
        if companion in selection:
            selection = [app for app in selection if app != companion]
            if target not in selection and target_work is not None:
                selection.append(target)
        changed = True
    if changed:
        state.checkpoints = checkpoints
        state.selection = selection
        state.known_apps = known_apps
    return changed


async def _merge_entries(db, user_id: int, source_work: int, target_work: int) -> None:
    source = await db.scalar(select(GameEntry).where(GameEntry.user_id == user_id, GameEntry.work_id == source_work))
    if source is None:
        return
    target = await db.scalar(select(GameEntry).where(GameEntry.user_id == user_id, GameEntry.work_id == target_work))
    if target is None:
        source.work_id = target_work
        source.revision = (source.revision or 0) + 1
        return
    target.total_seconds = (target.total_seconds or 0) + (source.total_seconds or 0)
    for field in ('score', 'start_date', 'finish_date', 'completion_seconds', 'completion_source'):
        if getattr(target, field) is None:
            setattr(target, field, getattr(source, field))
    if source.notes and source.notes != target.notes:
        target.notes = '\n\n'.join(filter(None, (target.notes, source.notes)))
    target.revision = (target.revision or 0) + 1
    await db.execute(delete(GameAchievementUnlock).where(
        GameAchievementUnlock.user_id == user_id, GameAchievementUnlock.work_id == source_work))
    await db.execute(delete(GameChildState).where(GameChildState.base_entry_id == source.id))
    await db.delete(source)


async def _remove_entry(db, user_id: int, work_id: int) -> None:
    entry = await db.scalar(select(GameEntry).where(GameEntry.user_id == user_id, GameEntry.work_id == work_id))
    if entry is None:
        return
    await db.execute(delete(GameAchievementUnlock).where(
        GameAchievementUnlock.user_id == user_id, GameAchievementUnlock.work_id == work_id))
    await db.execute(delete(GameChildState).where(GameChildState.base_entry_id == entry.id))
    await db.delete(entry)
