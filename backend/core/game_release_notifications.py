"""Per-user release notifications for planned games and their DLCs."""
from datetime import date, datetime, timezone

from sqlalchemy import select, tuple_, update
from sqlalchemy.dialects.postgresql import insert

from core.game_release_dates import bounds
from models.catalogue import CatalogueEntity, CatalogueRelationship
from models.games import GameEntry, GameReleaseNotificationIgnore, GameReleaseNotificationObservation
from models.tracking import SyncReview, TrackingPreferences

DATE_KIND = 'game_release_date'
RELEASE_KIND = 'game_release'
DLC_DATE_KIND = 'game_dlc_release_date'
DLC_RELEASE_KIND = 'game_dlc_release'
DLC_RELATIONS = ('dlc', 'expansion', 'standalone_expansion')
PARENT_STATUSES = ('planning', 'playing', 'played', 'completed')


def _release_date(entity):
    value = (entity.attributes or {}).get('release_date')
    return value if isinstance(value, str) and bounds({'release_date': value, **(entity.attributes or {})}) else None


def _released(value, today):
    interval = bounds({'release_date': value}) if value else None
    return bool(interval and interval[0] <= today.isoformat())


def _event_key(kind, work_id, release_date):
    return f'{kind}:{work_id}:{release_date}'


def _message(title, release_date, kind):
    if kind in (DATE_KIND, DLC_DATE_KIND):
        return f'{title} — release date: {release_date}'
    return f'{title} is now released'


async def _subjects(db):
    rows = (await db.execute(
        select(GameEntry, CatalogueEntity)
        .join(CatalogueEntity, CatalogueEntity.id == GameEntry.work_id)
        .where(GameEntry.status.in_(PARENT_STATUSES), CatalogueEntity.kind == 'game',
               ~select(CatalogueRelationship.id).where(
                   CatalogueRelationship.target_id == CatalogueEntity.id,
                   CatalogueRelationship.relation.in_(DLC_RELATIONS),
               ).exists())
    )).all()
    subjects = [(entry.user_id, work, entry.listed_at, False) for entry, work in rows if entry.status == 'planning']
    parents = {work.id: (user_id, listed_at, entry.status) for entry, work in rows
               for user_id, listed_at in [(entry.user_id, entry.listed_at)]}
    if not parents:
        return subjects
    related = (await db.execute(
        select(CatalogueRelationship, CatalogueEntity)
        .join(CatalogueEntity, CatalogueEntity.id == CatalogueRelationship.source_id)
        .where(CatalogueRelationship.target_id.in_(parents),
               CatalogueRelationship.relation.in_(DLC_RELATIONS),
               CatalogueRelationship.attributes['source_active'].astext.is_distinct_from('false'))
    )).all()
    seen_children = set()
    for edge, child in related:
        user_id, listed_at, parent_status = parents[edge.target_id]
        if parent_status not in PARENT_STATUSES:
            continue
        if (user_id, child.id) in seen_children:
            continue
        seen_children.add((user_id, child.id))
        subjects.append((user_id, child, listed_at, True))
    return subjects


async def _notice(db, *, user_id, work, release_date, kind):
    key = _event_key(kind, work.id, release_date)
    payload = {
        'title': work.name,
        'work_id': work.id,
        'release_date': release_date,
        'image_url': work.image_url,
        'is_dlc': kind in (DLC_DATE_KIND, DLC_RELEASE_KIND),
        'resolve_url': f'/games/{work.id}',
    }
    statement = insert(SyncReview).values(
        user_id=user_id, kind=kind, state='pending', season_event_key=key,
        message=_message(work.name, release_date, kind), priority='low', payload=payload,
    ).on_conflict_do_nothing(index_elements=[SyncReview.user_id, SyncReview.season_event_key])
    await db.execute(statement)


async def refresh_game_release_notifications(db, today: date | None = None) -> dict[str, int]:
    today = today or date.today()
    subjects = await _subjects(db)
    if not subjects:
        return {'date_notices': 0, 'release_notices': 0}
    user_ids = {row[0] for row in subjects}
    pref_rows = (await db.execute(select(TrackingPreferences).where(TrackingPreferences.user_id.in_(user_ids)))).scalars().all()
    prefs = {row.user_id: row for row in pref_rows}
    keys = [(user_id, work.id) for user_id, work, _, _ in subjects]
    observations = {(row.user_id, row.work_id): row for row in (await db.execute(
        select(GameReleaseNotificationObservation).where(
            tuple_(GameReleaseNotificationObservation.user_id, GameReleaseNotificationObservation.work_id).in_(keys)
        )
    )).scalars()}
    ignored = set((await db.execute(select(GameReleaseNotificationIgnore.user_id, GameReleaseNotificationIgnore.work_id)
                   .where(GameReleaseNotificationIgnore.user_id.in_(user_ids)))).all())
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    date_notices = release_notices = 0
    for user_id, work, listed_at, is_dlc in subjects:
        key = (user_id, work.id)
        if key in ignored:
            continue
        value = _release_date(work)
        row = observations.get(key)
        if row is None:
            row = GameReleaseNotificationObservation(user_id=user_id, work_id=work.id,
                baseline_date=value, observed_date=value, release_processed=bool(value and _released(value, today)))
            db.add(row)
            # A provider update after list admission is a valid first discovery.
            discovered_after_add = bool(listed_at and work.updated_at and work.updated_at > listed_at)
            if not (discovered_after_add and value):
                continue
            previous = None
        else:
            previous = row.observed_date
            if previous == value:
                continue
            row.observed_date = value
            row.updated_at = now
        if not value:
            continue
        released = _released(value, today)
        date_kind = DLC_DATE_KIND if is_dlc else DATE_KIND
        release_kind = DLC_RELEASE_KIND if is_dlc else RELEASE_KIND
        pref = prefs.get(user_id)
        date_enabled = bool(pref is None or pref.game_release_dates)
        release_enabled = bool(pref is None or pref.game_releases) if not is_dlc else bool(pref is None or pref.game_dlc_announcements)
        if previous is not None and not _released(previous, today) and released and not row.release_processed:
            if release_enabled:
                await _notice(db, user_id=user_id, work=work, release_date=value, kind=release_kind)
                release_notices += 1
            row.release_processed = True
        elif previous is None and released:
            if release_enabled:
                await _notice(db, user_id=user_id, work=work, release_date=value, kind=release_kind)
                release_notices += 1
            row.release_processed = True
        elif not released and previous != value and date_enabled:
            await db.execute(update(SyncReview).where(
                SyncReview.user_id == user_id,
                SyncReview.kind == date_kind,
                SyncReview.payload['work_id'].astext == str(work.id),
                SyncReview.dismissed_at.is_(None),
            ).values(dismissed_at=now, state='corrected'))
            await _notice(db, user_id=user_id, work=work, release_date=value, kind=date_kind)
            date_notices += 1
            row.release_processed = False
        elif released:
            row.release_processed = True
    await db.commit()
    return {'date_notices': date_notices, 'release_notices': release_notices}


async def ignore_game_release_notifications(db, user_id: int, work_id: int):
    await db.execute(insert(GameReleaseNotificationIgnore).values(user_id=user_id, work_id=work_id)
                     .on_conflict_do_nothing(index_elements=[GameReleaseNotificationIgnore.user_id, GameReleaseNotificationIgnore.work_id]))
    await db.execute(update(SyncReview).where(
        SyncReview.user_id == user_id,
        SyncReview.kind.in_((DATE_KIND, RELEASE_KIND, DLC_DATE_KIND, DLC_RELEASE_KIND)),
        SyncReview.payload['work_id'].astext == str(work_id),
        SyncReview.dismissed_at.is_(None),
    ).values(dismissed_at=datetime.utcnow(), state='corrected'))
