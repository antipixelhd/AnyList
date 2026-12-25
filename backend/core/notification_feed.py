"""Private notification reads, separate from operational delivery queues."""
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from sqlalchemy import case, func, literal_column, or_, select, update

from core import tracking_projection
from core.import_notifications import active_import_drafts, active_import_events
from models import Media, MediaServerConnection
from models.sync import SyncJob, SyncStatus
from models.tracking import SyncReview, TrackingPreferences

HIGH_REVIEW_KINDS = ('initial_import', 'initial_cloud_import', 'conflict', 'cloud_conflict', 'rating_conflict',
    'deletion_conflict', 'unmatched_import', 'library_conflict', 'watch_conflict', 'progress_conflict', 'resume_conflict')
FAILURE_PROVIDERS = ('trakt', 'simkl', 'mdblist')


class NotificationSources(NamedTuple):
    reviews: bool = True
    failures: bool = True
    drafts: bool = True


def priority_expression():
    return case((SyncReview.kind.in_(HIGH_REVIEW_KINDS), 'high'),
        (SyncReview.kind == 'outbound_pending', 'medium'), else_=func.coalesce(func.nullif(SyncReview.priority, ''), 'low'))


def retained_reviews(user_id, cutoff):
    return select(SyncReview.id).where(
        SyncReview.user_id == user_id, SyncReview.dismissed_at.is_(None),
        or_(SyncReview.state == 'pending', SyncReview.state.is_(None),
            SyncReview.created_at >= cutoff, priority_expression() != 'low'),
    )


def notification_source_columns(user_id, now):
    """Prove absence in the existing viewer read before hydrating any sources."""
    prefs = TrackingPreferences
    cutoff = now - func.make_interval(0, 0, 0, func.coalesce(prefs.low_priority_retention_days, 7))
    reviews = retained_reviews(user_id, cutoff).where(
        SyncReview.kind != 'outbound_pending',
        or_(func.coalesce(prefs.low_priority_notifications, True),
            SyncReview.state == 'pending', priority_expression() != 'low'),
    ).correlate(prefs)
    failures = select(SyncJob.id).where(
        SyncJob.user_id == user_id,
        # A constant predicate lets PostgreSQL use the partial index with a generic plan.
        SyncJob.status == literal_column("'failed'"),
        or_(SyncJob.connection_id.is_not(None), SyncJob.source.in_(FAILURE_PROVIDERS)),
    )
    return reviews.exists(), failures.exists(), active_import_drafts(user_id, now).exists()


async def retire_expired_reviews(db, user_id, retention_days):
    """Extending retention must not resurrect already expired quiet notices."""
    now = datetime.utcnow()
    await db.execute(update(SyncReview).where(SyncReview.user_id == user_id,
        SyncReview.dismissed_at.is_(None), SyncReview.state != 'pending',
        SyncReview.created_at < now-timedelta(days=retention_days), priority_expression() == 'low')
        .values(dismissed_at=now).execution_options(synchronize_session=False))


def review_data(review, media):
    return {'id': review.id, 'kind': review.kind, 'state': review.state, 'provider': review.provider,
        'message': review.message, 'previous_status': review.previous_status, 'proposed_status': review.proposed_status,
        'previous_score': review.previous_score, 'proposed_score': review.proposed_score,
        'season_number': review.season_number, 'priority': review_priority(review),
        'dismissible': review.state != 'pending' or review.kind in {'new_season_release_date', 'new_season_release'},
        'payload': review.payload or {}, 'media': tracking_projection.notification_media_data(media) if media else None,
        'created_at': review.created_at}


async def season_release_actions(db, user_id, notices):
    """Offer actions for the season's current list placement, including inferred rows."""
    from core import screen_list
    from core.episode_order import normalize_order_key
    from models import TrackedEntry, UserShowEpisodeOrder
    from models.base import MediaType

    pending = [(review, media) for review, media in notices
               if review.kind == 'new_season_release' and review.state == 'pending'
               and media is not None and media.media_type == MediaType.series
               and review.season_number and review.season_number > 0]
    if not pending:
        return {}
    titles = {media.id: media for _, media in pending}
    entries = {entry.media_id: (entry, normalize_order_key(order)) for entry, order in (
        await db.execute(select(TrackedEntry, UserShowEpisodeOrder.episode_order)
            .join(Media, Media.id == TrackedEntry.media_id)
            .outerjoin(UserShowEpisodeOrder, (UserShowEpisodeOrder.user_id == user_id)
                & (UserShowEpisodeOrder.series_tmdb_id == Media.tmdb_id))
            .where(TrackedEntry.user_id == user_id, TrackedEntry.media_id.in_(titles)))).all()}
    placements = await screen_list.series_placements(db, user_id, [
        (media_id, entry, titles[media_id].tmdb_data or {}, titles[media_id].tvdb_air_schedule)
        for media_id, (entry, order) in entries.items() if order == 'tmdb:aired'
        and (screen_list.can_detach(entry) or entry.progress > 0)])
    result = {}
    for review, media in pending:
        entry, order = entries.get(media.id, (None, None))
        # Release notices use aired season numbers, which may have different
        # meanings in another episode order.
        if entry is None or order != 'tmdb:aired':
            continue
        placement = placements.get(media.id)
        status = (entry.season_list_statuses or {}).get(order, {}).get(str(review.season_number))
        if status is None and placement:
            status = next((state for season, state in placement.active
                           if season.order == order and season.number == review.season_number), None)
        result[review.id] = ([] if status == 'watching' else ['add_watching'] if status == 'planning'
                             else ['add_watching', 'add_planning'])
    return result


async def review_feed_data(db, user_id, rows):
    actions = await season_release_actions(db, user_id, rows)
    events = [review_data(review, media) for review, media in rows]
    for event in events:
        if event['kind'] == 'new_season_release':
            event['season_actions'] = actions.get(event['id'], [])
    return events


async def review_notifications(db, user_id, prefs, now):
    cutoff = now - timedelta(days=prefs.low_priority_retention_days if prefs else 7)
    # Apply retention before the existing 100-item window, matching the inbox.
    # Expiration is a read predicate here; opening the full inbox persists cleanup.
    rows = (await db.execute(retained_reviews(user_id, cutoff).with_only_columns(SyncReview, Media)
        .outerjoin(Media, Media.id == SyncReview.media_id)
        .order_by(SyncReview.created_at.desc(), SyncReview.id.desc()).limit(100))).all()
    rows = [(r, m) for r, m in rows if r.kind != 'outbound_pending'
        and (not prefs or prefs.low_priority_notifications or review_priority(r) != 'low' or r.state == 'pending')]
    from core.watch_removal_reviews import project_watch_reviews, watch_removal_sources
    sources = {source for review, _ in rows for source in watch_removal_sources(review)}
    connection_types = dict((await db.execute(select(MediaServerConnection.id, MediaServerConnection.type)
        .where(MediaServerConnection.user_id == user_id, MediaServerConnection.id.in_(sources)))).all()) if sources else {}
    return await project_watch_reviews(db, rows, await review_feed_data(db, user_id, rows), connection_types)


async def failure_notifications(db, user_id):
    jobs = (await db.execute(select(SyncJob.source, SyncJob.status, SyncJob.connection_id,
        SyncJob.error_message, SyncJob.updated_at, MediaServerConnection.name)
        .outerjoin(MediaServerConnection, (MediaServerConnection.id == SyncJob.connection_id)
            & (MediaServerConnection.user_id == user_id))
        .where(SyncJob.user_id == user_id)
        .order_by(SyncJob.updated_at.desc(), SyncJob.id.desc()).limit(200))).all()
    names = {row.connection_id: row.name for row in jobs if row.name is not None}
    return connection_failure_events(jobs, names)


async def notification_feed(db, user_id, prefs, *, sources=NotificationSources(), now=None):
    """Only user notifications: never hydrate delivery queues or sync statistics."""
    if now is None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
    events = await review_notifications(db, user_id, prefs, now) if sources.reviews else []
    failures = await failure_notifications(db, user_id) if sources.failures else []
    imports = await active_import_events(db, user_id, now) if sources.drafts else []
    return {'pending': sum(event['state'] == 'pending' for event in events) + len(failures) + len(imports),
        'results': imports + failures + events, 'outbound': []}



def review_priority(review: SyncReview) -> str:
    if review.kind in HIGH_REVIEW_KINDS:
        return 'high'
    if review.kind == 'outbound_pending':
        return 'medium'
    return review.priority or 'low'


_AUTH_FAILURE_MARKERS = (
    '401', '403', 'auth', 'forbidden', 'invalid token', 'permission',
    'refresh token', 'token expired', 'unauthorized',
)


def connection_failure_events(jobs, connection_names):
    """Project durable job history into one current alert per provider/connection."""
    groups = {}
    for job in jobs:
        source = job.source.value if hasattr(job.source, 'value') else str(job.source)
        if job.connection_id is not None:
            key = f'connection:{job.connection_id}'
            title = connection_names.get(job.connection_id, source.title())
            resolve_url = f'/connections#conn-body-{job.connection_id}'
        elif source in FAILURE_PROVIDERS:
            key = f'provider:{source}'
            title = source.title() if source != 'mdblist' else 'MDBList'
            resolve_url = f'/connections#{source}-body'
        else:
            continue
        group = groups.setdefault(key, {
            'title': title, 'provider': source, 'resolve_url': resolve_url,
            'failures': [], 'closed': False,
        })
        if group['closed']:
            continue
        if job.status == SyncStatus.completed:
            group['closed'] = True
        elif job.status == SyncStatus.failed:
            group['failures'].append(job)

    results = []
    for key, group in groups.items():
        failures = group['failures']
        if not failures:
            continue
        error = (failures[0].error_message or '').lower()
        auth_failure = any(marker in error for marker in _AUTH_FAILURE_MARKERS)
        if not auth_failure and len(failures) < 2:
            continue
        title = group['title']
        message = (f'{title} needs authorization before AnyList can sync again.' if auth_failure else
            f'{title} has failed to sync repeatedly. Check the connection and retry it.')
        results.append({
            'id': f'connection-failure:{key}', 'kind': 'connection_failure',
            'state': 'pending', 'provider': group['provider'], 'message': message,
            'previous_status': None, 'proposed_status': None, 'previous_score': None,
            'proposed_score': None, 'season_number': None, 'priority': 'high',
            'dismissible': False, 'payload': {
                'title': title, 'resolve_url': group['resolve_url'],
                'reason': 'authorization' if auth_failure else 'repeated_failure',
            }, 'media': None, 'created_at': failures[0].updated_at,
        })
    return results
