# ruff: noqa
from ._shared import *

async def tracking_delivery_status(job_id: int, db: AsyncSession = Depends(get_db, scope="function"),
                                   viewer: User = Depends(get_tracking_write_user)):
    job = (await db.execute(select(TrackingDeliveryJob).where(
        TrackingDeliveryJob.id == job_id,
        TrackingDeliveryJob.user_id == viewer.id,
    ))).scalar_one_or_none()
    if job is None:
        raise HTTPException(404, "Delivery job not found")
    return {
        "id": job.id,
        "media_id": job.media_id,
        "state": job.state,
        "changes": job.changes,
        "detail": job.detail,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }

async def activity(db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                   viewer: Annotated[User, Depends(get_current_user)], cursor: str | None = None) -> dict:
    from core.activity_ratings import attach_series_ratings

    followed = select(Follow.following_id).where(Follow.follower_id == viewer.id)
    watermark = datetime.now(timezone.utc).replace(tzinfo=None)
    query = (select(TrackingActivity, Media, User, UserProfileData).join(Media, Media.id == TrackingActivity.media_id)
        .join(User, User.id == TrackingActivity.user_id).outerjoin(UserProfileData, UserProfileData.user_id == User.id)
        .where((User.id.in_(followed)) & (UserProfileData.privacy_level == PrivacyLevel.public)))
    incremental = cursor is not None
    if incremental:
        after_at, after_id = decode_activity_cursor(cursor)
        query = query.where(or_(
            TrackingActivity.created_at > after_at,
            (TrackingActivity.created_at == after_at) & (TrackingActivity.id > after_id),
        )).order_by(TrackingActivity.created_at.asc(), TrackingActivity.id.asc()).limit(61)
    else:
        query = query.order_by(TrackingActivity.created_at.desc(), TrackingActivity.id.desc()).limit(60)
    rows = (await db.execute(query)).all()
    has_more = incremental and len(rows) > 60
    if has_more:
        rows = rows[:60]
    if not await anime_is_visible(db):rows=[row for row in rows if not tracking_projection.is_anime(row[1])]
    presentation_rows = list(reversed(rows)) if incremental else rows
    if has_more and rows:
        next_cursor = encode_activity_cursor(rows[-1][0].created_at, rows[-1][0].id)
    else:
        next_cursor = encode_activity_cursor(watermark, 0)
    cards = tracking_projection.activity_data(presentation_rows, include_user=True, limit=60)
    await attach_series_ratings(db, cards)
    return {"results":cards,"cursor":next_cursor,"has_more":has_more}
