"""Publish the display projection from authoritative activity windows."""

import asyncio
import json
import logging
import os
from datetime import date
from types import SimpleNamespace

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from core.config import settings
from core.game_activity import PUBLIC_FIELDS
from core.season_releases import parse_release_day
from core.tracking_projection import group_screen_activity
from models import Media
from models.games import GameActivity
from models.tracking import TrackingActivity


_GROUP = """domain = :domain AND author_id = :author_id AND subject_id = :subject_id
           AND source_group = :source_group"""
_DOMAIN = "CASE WHEN kind = 'game' THEN 'game' ELSE 'screen' END"
_SOURCES = {
    'screen': ('tracking_activity', 'media_id', 'activity_screen_group(payload, created_at)'),
    'game': ('game_activity', 'work_id', 'activity_game_group(payload, id)'),
}
log = logging.getLogger(__name__)


def enabled():
    override = settings.activity_cards_read_model
    return override if override is not None else os.getenv('PREVIEW_SLOT') == 'beta'


async def scan_history(db, domain, *, limit=500):
    """Persist the cursor and invalidate a bounded batch in the same commit."""
    table, subject, group = _SOURCES[domain]
    params = {'domain': domain, 'limit': limit}
    await db.execute(text(f"""
        INSERT INTO activity_card_backfill (domain, stop_id)
        SELECT :domain, COALESCE(max(id), 0) FROM {table}
        ON CONFLICT (domain) DO NOTHING
    """), params)
    state = (await db.execute(text("""
        SELECT scanned_id, stop_id FROM activity_card_backfill WHERE domain = :domain FOR UPDATE
    """), params)).one()
    if state.scanned_id == state.stop_id:
        return False
    await db.execute(text(f"""
        WITH batch AS MATERIALIZED (
            SELECT id, user_id, {subject} AS subject_id, {group} AS source_group
            FROM {table}
            WHERE id > :scanned_id AND id <= :stop_id ORDER BY id LIMIT :limit
        ), queued AS (
            INSERT INTO activity_card_jobs (domain, author_id, subject_id, source_group)
            SELECT DISTINCT :domain, user_id, subject_id, source_group FROM batch
            ORDER BY user_id, subject_id, source_group
            ON CONFLICT (domain, author_id, subject_id, source_group)
            DO UPDATE SET revision = EXCLUDED.revision, due_on = NULL, retry_at = NULL,
                hide_stale_on = least(activity_card_jobs.hide_stale_on, activity_card_jobs.due_on)
            WHERE activity_card_jobs.due_on IS NOT NULL
        )
        UPDATE activity_card_backfill
        SET scanned_id = COALESCE((SELECT max(id) FROM batch), stop_id)
        WHERE domain = :domain
    """), {**params, **state._mapping})
    return True


async def pending(db, *, today=None, limit=50):
    return (await db.execute(text("""
        SELECT domain, author_id, subject_id, source_group, revision
        FROM activity_card_jobs WHERE (due_on IS NULL OR due_on <= :today)
            AND (retry_at IS NULL OR retry_at <= clock_timestamp())
        ORDER BY due_on NULLS FIRST, revision LIMIT :limit
    """), {'today': today or date.today(), 'limit': limit})).mappings().all()


async def _project(db, job, today):
    author, subject, group = job['author_id'], job['subject_id'], job['source_group']
    if job['domain'] == 'game':
        activity = await db.scalar(select(GameActivity).where(
            GameActivity.user_id == author, GameActivity.work_id == subject,
            func.activity_game_group(GameActivity.payload, GameActivity.id) == group,
        ).order_by(GameActivity.created_at.desc(), GameActivity.id.desc()).limit(1))
        if activity is None:
            return [], None, {}
        details = activity.payload or {}
        return [{
            'key': f'game:{author}:{subject}:{details.get("window_started_at", activity.id)}',
            'kind': 'game', 'created_at': activity.created_at, 'status': activity.status, 'score': activity.score,
            'payload': {field: details[field] for field in PUBLIC_FIELDS if field in details},
        }], None, {}

    # A release correction and its trigger take the Media lock before touching
    # jobs. Taking it in the same order also covers a correction racing a
    # just-inserted activity row the correction's snapshot could not see.
    title = (await db.execute(select(Media.id, Media.media_type, Media.tmdb_data['seasons'].label('seasons'))
        .where(Media.id == subject).with_for_update(read=True))).one_or_none()
    if title is None or title.media_type.value not in ('movie', 'series'):
        return [], None, {}
    activities = (await db.scalars(select(TrackingActivity)
        .where(TrackingActivity.user_id == author, TrackingActivity.media_id == subject,
               func.activity_screen_group(TrackingActivity.payload, TrackingActivity.created_at) == group)
        .order_by(TrackingActivity.created_at.desc(), TrackingActivity.id.desc()))).all()
    kind = title.media_type.value
    media = SimpleNamespace(id=title.id, media_type=title.media_type, tmdb_data={'seasons': title.seasons or []})
    cards = group_screen_activity(((activity, media) for activity in activities), today=today)
    due = None
    if kind == 'series' and any(
        (activity.payload or {}).get('series_completed')
        or (activity.status == 'completed' and (activity.payload or {}).get('status_changed'))
        for activity in activities
    ):
        dates = (parse_release_day(season.get('air_date')) for season in ((media.tmdb_data or {}).get('seasons') or [])
                 if isinstance(season, dict) and (season.get('season_number') or 0) > 0)
        due = min((day for day in dates if day is not None and day > today), default=None)
    sources = {}
    for activity in activities:
        details = activity.payload or {}
        status = details.get('status_changed') is True and (
            activity.status in ('completed', 'dropped', 'paused', 'planning')
            or activity.status == 'watching' and details.get('started_watching') is True
        )
        finished = bool(details.get('finished_seasons'))
        if status or finished:
            milestone = 'completed' if status and activity.status == 'completed' else 'season' if finished else 'status'
            sources.setdefault(milestone, {'kind': kind, 'milestone': milestone, 'event_id': activity.id,
                                           'sort_at': activity.created_at.isoformat()})
    return [{**card, 'kind': kind} for card in cards], due, sources


async def reconcile(db, job, *, today=None):
    """Publish only if the exact invalidation read by the projector is still current."""
    cards, due, title_sources = await _project(db, job, today or date.today())
    if not await db.scalar(text(f"""
        DELETE FROM activity_card_jobs WHERE {_GROUP} AND revision = :revision RETURNING revision
    """), job):
        return False
    records = [{
        'card_id': card['key'], 'kind': card['kind'], 'sort_at': card['created_at'].isoformat(),
        'status': card['status'], 'score': card['score'], 'payload': card['payload'],
    } for card in cards]
    params = {**job, 'records': json.dumps(records, ensure_ascii=False), 'due': due}
    await db.execute(text(f"""
        DELETE FROM activity_cards
        WHERE author_id = :author_id AND subject_id = :subject_id AND source_group = :source_group
          AND ({_DOMAIN}) = :domain
          AND card_id NOT IN (SELECT value ->> 'card_id' FROM jsonb_array_elements(CAST(:records AS jsonb)))
    """), params)
    if records:
        await db.execute(text("""
            INSERT INTO activity_cards (card_id, kind, author_id, subject_id, source_group, sort_at, status, score, payload)
            SELECT card_id, kind, :author_id, :subject_id, :source_group, sort_at, status, score, payload
            FROM jsonb_to_recordset(CAST(:records AS jsonb)) AS c(
                card_id text, kind text, sort_at timestamp, status text, score double precision, payload jsonb
            )
            ON CONFLICT (card_id) DO UPDATE SET kind = EXCLUDED.kind, sort_at = EXCLUDED.sort_at,
                status = EXCLUDED.status, score = EXCLUDED.score, payload = EXCLUDED.payload
            WHERE (activity_cards.kind, activity_cards.sort_at, activity_cards.status,
                   activity_cards.score, activity_cards.payload) IS DISTINCT FROM
                  (EXCLUDED.kind, EXCLUDED.sort_at, EXCLUDED.status, EXCLUDED.score, EXCLUDED.payload)
        """), params)
    if job['domain'] == 'screen':
        await db.execute(text("""
            WITH input AS MATERIALIZED (
                SELECT * FROM jsonb_to_recordset(CAST(:sources AS jsonb)) AS c(
                    kind text, milestone text, event_id integer, sort_at timestamp)
            ), removed AS (
                DELETE FROM activity_title_sources WHERE author_id = :author_id AND subject_id = :subject_id
                    AND source_group = :source_group AND milestone NOT IN (SELECT milestone FROM input)
            )
                INSERT INTO activity_title_sources (author_id, kind, subject_id, source_group, milestone, event_id, sort_at)
                SELECT :author_id, kind, :subject_id, :source_group, milestone, event_id, sort_at FROM input
                ON CONFLICT (author_id, subject_id, source_group, milestone)
                DO UPDATE SET kind = EXCLUDED.kind, event_id = EXCLUDED.event_id, sort_at = EXCLUDED.sort_at
                WHERE (activity_title_sources.kind, activity_title_sources.event_id, activity_title_sources.sort_at)
                    IS DISTINCT FROM (EXCLUDED.kind, EXCLUDED.event_id, EXCLUDED.sort_at)
        """), {**params, 'sources': json.dumps(list(title_sources.values()))})
    if due:
        await db.execute(text("""
            INSERT INTO activity_card_jobs (domain, author_id, subject_id, source_group, due_on)
            VALUES (:domain, :author_id, :subject_id, :source_group, CAST(:due AS date))
        """), params)
    return True


async def run_batch(factory, history, *, limit=50, history_limit=100):
    """Reserve time for live edits while scanning history in small transactions."""
    async with factory() as db:
        jobs = await pending(db, limit=limit)
    if history and len(jobs) < limit:
        finished = set()
        async with factory.begin() as db:
            for domain in sorted(history):
                if not await scan_history(db, domain, limit=history_limit):
                    finished.add(domain)
            jobs = await pending(db, limit=limit)
        history.difference_update(finished)
    for job in jobs:
        try:
            async with factory.begin() as db:
                await reconcile(db, job)
        except (SQLAlchemyError, ValueError, TypeError, KeyError):
            log.exception('Activity cards could not be published; projection job retained')
            async with factory.begin() as db:
                await db.execute(text(f"""
                    UPDATE activity_card_jobs SET retry_at = clock_timestamp() + INTERVAL '30 seconds'
                    WHERE {_GROUP} AND revision = :revision
                """), job)
    return len(jobs)


async def scheduler():
    from db import AsyncSessionLocal

    history = set(_SOURCES)
    while True:
        try:
            count = await run_batch(AsyncSessionLocal, history)
        except SQLAlchemyError:
            log.exception('Activity card worker could not read progress; projection jobs retained')
            count = 0
        await asyncio.sleep(1 if count else 5)
