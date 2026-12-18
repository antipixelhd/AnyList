"""Public game activity is a projection of verified changes, never editor input."""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import and_, delete, or_, select, func, literal

from core.catalogue_normalize import image
from models import User, UserProfileData, Follow
from models.base import PrivacyLevel
from models.catalogue import CatalogueEntity
from models.games import GameActivity, GameEntry, GameChildState, GameAchievement, GameAchievementUnlock

PUBLIC_FLAGS = ('status_changed', 'rating_changed', 'hours_changed', 'achievements_changed', 'added_to_list')
PUBLIC_FIELDS = (*PUBLIC_FLAGS, 'previous_score', 'rating_first', 'total_seconds', 'achievement_percentage')


async def record_import(db,row,*,timezone_name='UTC'):
    """Historical onboarding milestones require dates; baseline counters are silent."""
    day=row.finish_date if row.status=='completed' else row.start_date if row.status in {'playing','played'} else None
    if day is None:return
    stamp=datetime.combine(day,time(12),ZoneInfo(timezone_name)).astimezone(timezone.utc).replace(tzinfo=None)
    exists=await db.scalar(select(GameActivity.id).where(GameActivity.user_id==row.user_id,
        GameActivity.work_id==row.work_id,GameActivity.status==row.status,GameActivity.created_at==stamp).limit(1))
    if exists:return
    db.add(GameActivity(user_id=row.user_id,work_id=row.work_id,status=row.status,score=row.score,created_at=stamp,
        payload={'status_changed':True,'rating_changed':False,'hours_changed':False,'achievements_changed':False,
            'added_to_list':False,'total_seconds':row.total_seconds,'imported':True}))


async def snapshot(db, entity, row, *, achievements=False):
    from core.game_tracking import achievement_summary
    exact = 0
    if achievements and isinstance(row, GameEntry):
        exact = await db.scalar(select(func.count()).select_from(GameAchievementUnlock).join(
            GameAchievement,GameAchievement.id==GameAchievementUnlock.achievement_id).where(GameAchievement.active.is_(True),
            GameAchievementUnlock.user_id == row.user_id, GameAchievementUnlock.work_id == row.work_id))
    progress = achievement_summary(entity, row, exact)
    return dict(status=row.status if row else None, score=row.score if row else None,
        total_seconds=row.total_seconds if isinstance(row, GameEntry) else None,
        achievements=[progress.mode, progress.count, progress.percentage] if achievements else None,
        listed=isinstance(row, GameEntry) or bool(row and row.base_entry_id is not None))


async def record(db, row, before, after):
    if before == after or not after['listed']:
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    status_transition = before['status'] != after['status']
    if status_transition and before['status'] == 'played':
        await db.execute(delete(GameActivity).where(
            GameActivity.user_id == row.user_id, GameActivity.work_id == row.work_id,
            GameActivity.status == 'played'))
    activity = None if status_transition else await db.scalar(select(GameActivity).where(
        GameActivity.user_id == row.user_id, GameActivity.work_id == row.work_id,
        GameActivity.created_at > now-timedelta(hours=24), GameActivity.created_at <= now,
        GameActivity.payload['window_started_at'].astext.is_not(None),
    ).order_by(GameActivity.created_at.desc(), GameActivity.id.desc()).limit(1))
    if activity:
        start = datetime.fromisoformat(activity.payload['window_started_at'])
        if not start <= now < start+timedelta(hours=24):
            activity = None
    details = dict(activity.payload) if activity else {'window_started_at': now.isoformat()}
    for field in ('status', 'score', 'total_seconds', 'achievements', 'listed'):
        if field == 'achievements' and after[field] is None:
            continue
        details.setdefault(f'{field}_start', before[field])
    details.update(status_changed=details['status_start'] != after['status'],
        rating_changed=details['score_start'] != after['score'],
        previous_score=details['score_start'], rating_first=details['score_start'] is None,
        hours_changed=details['total_seconds_start'] != after['total_seconds'],
        achievements_changed=details['achievements_start'] != after['achievements'] if after['achievements'] is not None else details.get('achievements_changed', False),
        added_to_list=not details['listed_start'] and after['listed'],
        total_seconds=after['total_seconds'])
    if after['achievements'] is not None:
        details['achievement_percentage'] = after['achievements'][2]
    if not any(details[flag] for flag in PUBLIC_FLAGS):
        if activity:
            await db.delete(activity)
        return
    if activity is None:
        activity = GameActivity(user_id=row.user_id, work_id=row.work_id)
        db.add(activity)
    activity.status, activity.score, activity.payload, activity.created_at = after['status'], after['score'], details, now


async def rows(db, user_ids, *, limit=60, work_id=None, public_only=False):
    query = (select(GameActivity, CatalogueEntity.id, CatalogueEntity.name, CatalogueEntity.image_url,
        User.username, UserProfileData.display_name, UserProfileData.avatar_path, GameEntry.completion_seconds,
        CatalogueEntity.attributes['game_class'].astext)
        .join(CatalogueEntity, CatalogueEntity.id == GameActivity.work_id)
        .join(User, User.id == GameActivity.user_id)
        .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
        .outerjoin(GameEntry, and_(GameEntry.user_id == GameActivity.user_id, GameEntry.work_id == GameActivity.work_id))
        .outerjoin(GameChildState, and_(GameChildState.user_id == GameActivity.user_id, GameChildState.work_id == GameActivity.work_id))
        .where(GameActivity.user_id.in_(user_ids), or_(GameEntry.id.is_not(None), GameChildState.base_entry_id.is_not(None)),
            or_(*(GameActivity.payload[flag].as_boolean().is_(True) for flag in PUBLIC_FLAGS))))
    if public_only:
        query = query.where(UserProfileData.privacy_level == PrivacyLevel.public)
    if work_id is not None:
        query = query.where(GameActivity.work_id == work_id)
    from core.list_categories import resolve
    from models import UserSettings
    query=query.add_columns(UserSettings.preferences).outerjoin(UserSettings,UserSettings.user_id==User.id)
    result = []
    for activity, work_id, title, poster, username, display_name, avatar_path, completion_seconds, game_class, preferences in (await db.execute(query.order_by(
        GameActivity.created_at.desc(), GameActivity.id.desc()).limit(limit))).all():
        details = activity.payload or {}
        result.append(dict(key=f'game:{activity.user_id}:{work_id}:{details.get("window_started_at", activity.id)}',
            user_id=activity.user_id, username=username, display_name=display_name or username,
            has_avatar=bool(avatar_path), status=activity.status, score=activity.score,
            status_label=next(category.label for category in resolve(preferences=preferences).categories if category.id==activity.status),
            # Read the current first-completion fact through the existing owner/work
            # join. Old events update retroactively without writes or reordering.
            payload={**{key: details[key] for key in PUBLIC_FIELDS if key in details},
                'completion_seconds': completion_seconds}, created_at=activity.created_at,
            media=dict(id=work_id, type='game', game_class=game_class, title=title, poster=image(poster))))
    return result


def following_ids(viewer_id):
    return select(Follow.following_id).where(Follow.follower_id == viewer_id)


def social_people_query(viewer_id, work_id, *, rated_following=False):
    from sqlalchemy import union_all
    from models import UserSettings

    membership = union_all(
        select(GameEntry.user_id, GameEntry.status, GameEntry.score, GameEntry.total_seconds).where(GameEntry.work_id == work_id),
        select(GameChildState.user_id, GameChildState.status, GameChildState.score, literal(None).label('total_seconds')).where(
            GameChildState.work_id == work_id, GameChildState.base_entry_id.is_not(None)),
    ).subquery()
    following = and_(User.id.in_(following_ids(viewer_id)), UserProfileData.privacy_level == PrivacyLevel.public)
    visible = and_(following, membership.c.score.is_not(None), User.id != viewer_id) if rated_following else or_(User.id == viewer_id, following)
    return select(User.id, User.username, UserProfileData.display_name, UserProfileData.avatar_path,
        membership.c.status, membership.c.score, membership.c.total_seconds, UserSettings.preferences['list_categories'].label('categories')
    ).join(membership, membership.c.user_id == User.id).outerjoin(
        UserProfileData, UserProfileData.user_id == User.id).outerjoin(UserSettings, UserSettings.user_id == User.id).where(visible)


def present_social_people(rows, viewer_id):
    from core.list_categories import resolve

    rank = {'completed': 0, 'played': 0, 'playing': 1, 'paused': 2, 'dropped': 3, 'planning': 4}
    people = [dict(id=row['id'], username=row['username'], display_name=row['display_name'] or row['username'],
        has_avatar=bool(row['avatar_path']), status=row['status'], score=row['score'], total_seconds=row['total_seconds'],
        status_label=next(category.label for category in resolve(preferences={'list_categories': row['categories']}).categories
                          if category.id == row['status']), self=row['id'] == viewer_id)
        for row in rows]
    people.sort(key=lambda row: (rank.get(row['status'], 99), row['score'] is None, -(row['score'] or 0), not row['self'], row['display_name'].casefold()))
    return people


async def social_people(db, viewer_id, work_id, *, rated_following=False):
    rows = (await db.execute(social_people_query(viewer_id, work_id, rated_following=rated_following))).mappings()
    return present_social_people(rows, viewer_id)
