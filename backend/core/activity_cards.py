"""Publish the display projection from authoritative activity windows."""

import asyncio
import json
import logging
import os
from collections import defaultdict
from datetime import date
from types import SimpleNamespace

from sqlalchemy import func, select, text, tuple_
from sqlalchemy.exc import SQLAlchemyError

from core.config import settings
from core.game_activity import PUBLIC_FIELDS
from core.season_releases import parse_release_day
from core.tracking_projection import group_screen_activity
from models import Media, User
from models.games import GameActivity
from models.tracking import TrackingActivity


_GROUP = """domain = :domain AND author_id = :author_id AND subject_id = :subject_id
           AND source_group = :source_group"""
_JOB_COLUMNS = ('domain', 'author_id', 'subject_id', 'source_group')
_JOB_RECORDS = """jsonb_to_recordset(CAST(:jobs AS jsonb)) AS input(
    domain text, author_id integer, subject_id integer, source_group text, revision bigint,
    cards jsonb, milestones jsonb, due_on date
)"""
_JOB_MATCH = """j.domain = input.domain AND j.author_id = input.author_id
    AND j.subject_id = input.subject_id AND j.source_group = input.source_group"""
_SOURCES = {
    'screen': ('tracking_activity', 'media_id', 'activity_screen_group(payload, created_at)'),
    'game': ('game_activity', 'work_id', 'activity_game_group(payload, id)'),
}
_PUBLICATION_BATCH_SIZE = 12
_PUBLISHER_SQL = '/* activity_publisher */'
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


def _game_cards(activities):
    if not activities:
        return []
    activity = activities[0]
    details = activity.payload or {}
    window = details.get('window_started_at', activity.id)
    return [{
        'key': f'game:{activity.user_id}:{activity.work_id}:{window}',
        'kind': 'game', 'created_at': activity.created_at, 'status': activity.status, 'score': activity.score,
        'payload': {field: details[field] for field in PUBLIC_FIELDS if field in details},
    }]


def _screen_cards(activities, title, today):
    if title is None:
        return [], None, []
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
    return [{**card, 'kind': kind} for card in cards], due, list(sources.values())


async def _available_ids(db, column, ids):
    """Distinguish a busy source row from a row that was deleted."""
    return set(await db.scalars(select(column).prefix_with(_PUBLISHER_SQL).where(column.in_(ids)))) if ids else set()


async def _project(db, jobs, today):
    keys = defaultdict(list)
    for job in jobs:
        keys[job['domain']].append(tuple(job[key] for key in _JOB_COLUMNS[1:]))
    activities = defaultdict(list)
    titles = {}
    busy_titles = set()
    for domain, model, subject, stamp in (
        ('screen', TrackingActivity, TrackingActivity.media_id, TrackingActivity.created_at),
        ('game', GameActivity, GameActivity.work_id, GameActivity.id),
    ):
        if domain not in keys:
            continue
        if domain == 'screen':
            # Lock the screen catalogue rows before reading activity. Release
            # corrections take the catalogue lock before invalidating receipts.
            subjects = {key[1] for key in keys[domain]}
            rows = (await db.execute(select(Media.id, Media.media_type, Media.tmdb_data['seasons'].label('seasons'))
                .where(Media.id.in_(subjects)).order_by(Media.id).with_for_update(read=True, skip_locked=True))).all()
            busy_titles = await _available_ids(db, Media.id, subjects - {row.id for row in rows})
            titles = {row.id: row for row in rows if row.media_type.value in ('movie', 'series')}
        group = getattr(func, f'activity_{domain}_group')(model.payload, stamp)
        rows = await db.execute(select(model, subject, group)
            .where(tuple_(model.user_id, subject, group).in_(keys[domain]), ~subject.in_(busy_titles) if domain == 'screen' else True)
            .order_by(model.created_at.desc(), model.id.desc()))
        for activity, subject_id, source_group in rows:
            activities[domain, activity.user_id, subject_id, source_group].append(activity)
    records = []
    for job in jobs:
        key = tuple(job[field] for field in _JOB_COLUMNS)
        if job['domain'] == 'screen':
            if job['subject_id'] in busy_titles:
                continue
            cards, due, sources = _screen_cards(activities[key], titles.get(job['subject_id']), today)
        else:
            cards, due, sources = _game_cards(activities[key]), None, []
        records.append({**job, 'due_on': due.isoformat() if due else None, 'milestones': sources, 'cards': [{
            'card_id': card['key'], 'kind': card['kind'], 'sort_at': card['created_at'].isoformat(),
            'status': card['status'], 'score': card['score'], 'payload': card['payload'],
        } for card in cards]})
    return records


async def _reconcile_batch(db, jobs, today):
    records = await _project(db, jobs, today)
    if not records:
        return 0
    # Card upserts need the author FK lock. Acquire it after grouping and before
    # touching receipts. Leave rows locked by editors for the next turn.
    authors = {record['author_id'] for record in records}
    locked = set(await db.scalars(select(User.id).prefix_with(_PUBLISHER_SQL).where(User.id.in_(authors)).order_by(User.id)
        .with_for_update(read=True, key_share=True, skip_locked=True)))
    busy = await _available_ids(db, User.id, authors - locked)
    records = [record for record in records if record['author_id'] not in busy]
    if not records:
        return 0
    # A newer write may have replaced a receipt while grouping was in progress.
    # Skip busy rows and fence the entire publication by the exact revisions.
    claimed = set((await db.execute(text(f"""
        WITH locked AS MATERIALIZED (
            SELECT j.{', j.'.join(_JOB_COLUMNS)} FROM activity_card_jobs j
            JOIN {_JOB_RECORDS} ON {_JOB_MATCH} AND j.revision = input.revision
            ORDER BY j.domain, j.author_id, j.subject_id, j.source_group
            FOR UPDATE OF j SKIP LOCKED
        )
        DELETE FROM activity_card_jobs j USING locked input
        WHERE {_JOB_MATCH} RETURNING j.{', j.'.join(_JOB_COLUMNS)}
    """), {'jobs': json.dumps([{**{key: record[key] for key in _JOB_COLUMNS}, 'revision': record['revision']}
                               for record in records])})).tuples())
    records = [record for record in records if tuple(record[key] for key in _JOB_COLUMNS) in claimed]
    if not records:
        return 0
    params = {'jobs': json.dumps(records, ensure_ascii=False)}
    await db.execute(text(f"""
        WITH windows AS MATERIALIZED (SELECT * FROM {_JOB_RECORDS}),
        incoming_cards AS MATERIALIZED (
            SELECT w.author_id, w.subject_id, w.source_group, c.*
            FROM windows w CROSS JOIN LATERAL jsonb_to_recordset(w.cards) AS c(
                card_id text, kind text, sort_at timestamp, status text, score double precision, payload jsonb)
        ), removed_cards AS (
            DELETE FROM activity_cards c USING windows w
            WHERE c.author_id = w.author_id AND c.subject_id = w.subject_id AND c.source_group = w.source_group
                AND (CASE WHEN c.kind = 'game' THEN 'game' ELSE 'screen' END) = w.domain
                AND NOT EXISTS (SELECT FROM incoming_cards i WHERE i.card_id = c.card_id)
        ), saved_cards AS (
            INSERT INTO activity_cards (card_id, kind, author_id, subject_id, source_group, sort_at, status, score, payload)
            SELECT card_id, kind, author_id, subject_id, source_group, sort_at, status, score, payload FROM incoming_cards
            ON CONFLICT (card_id) DO UPDATE SET kind = EXCLUDED.kind, source_group = EXCLUDED.source_group,
                sort_at = EXCLUDED.sort_at, status = EXCLUDED.status, score = EXCLUDED.score, payload = EXCLUDED.payload
            WHERE (activity_cards.kind, activity_cards.source_group, activity_cards.sort_at, activity_cards.status,
                   activity_cards.score, activity_cards.payload) IS DISTINCT FROM
                  (EXCLUDED.kind, EXCLUDED.source_group, EXCLUDED.sort_at, EXCLUDED.status, EXCLUDED.score, EXCLUDED.payload)
        ), incoming_milestones AS MATERIALIZED (
            SELECT w.author_id, w.subject_id, w.source_group, m.*
            FROM windows w CROSS JOIN LATERAL jsonb_to_recordset(w.milestones) AS m(
                kind text, milestone text, event_id integer, sort_at timestamp)
        ), removed_milestones AS (
            DELETE FROM activity_title_sources m USING windows w
            WHERE w.domain = 'screen' AND (m.author_id, m.subject_id, m.source_group) =
                (w.author_id, w.subject_id, w.source_group)
                AND NOT EXISTS (SELECT FROM incoming_milestones i WHERE (i.author_id, i.subject_id, i.source_group,
                    i.milestone) = (m.author_id, m.subject_id, m.source_group, m.milestone))
        )
        INSERT INTO activity_title_sources (author_id, kind, subject_id, source_group, milestone, event_id, sort_at)
        SELECT author_id, kind, subject_id, source_group, milestone, event_id, sort_at FROM incoming_milestones
        ON CONFLICT (author_id, subject_id, source_group, milestone)
        DO UPDATE SET kind = EXCLUDED.kind, event_id = EXCLUDED.event_id, sort_at = EXCLUDED.sort_at
        WHERE (activity_title_sources.kind, activity_title_sources.event_id, activity_title_sources.sort_at)
            IS DISTINCT FROM (EXCLUDED.kind, EXCLUDED.event_id, EXCLUDED.sort_at)
    """), params)
    if any(record['due_on'] for record in records):
        await db.execute(text(f"""
            INSERT INTO activity_card_jobs (domain, author_id, subject_id, source_group, due_on)
            SELECT domain, author_id, subject_id, source_group, due_on FROM {_JOB_RECORDS} WHERE due_on IS NOT NULL
        """), params)
    return len(records)


async def reconcile(db, job, *, today=None):
    return bool(await _reconcile_batch(db, [dict(job)], today or date.today()))


async def _publish(factory, jobs):
    try:
        async with factory.begin() as db:
            return await _reconcile_batch(db, [dict(job) for job in jobs], date.today())
    except (SQLAlchemyError, ValueError, TypeError, KeyError):
        if len(jobs) > 1:
            # A bad window must not prevent unrelated authors from publishing.
            count = 0
            for job in jobs:
                count += await _publish(factory, [job])
            return count
        log.exception('Activity cards could not be published; projection job retained')
        async with factory.begin() as db:
            await db.execute(text(f"""
                UPDATE activity_card_jobs SET retry_at = clock_timestamp() + INTERVAL '30 seconds'
                WHERE {_GROUP} AND revision = :revision
            """), jobs[0])
        return 0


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
    for offset in range(0, len(jobs), _PUBLICATION_BATCH_SIZE):
        await _publish(factory, jobs[offset:offset + _PUBLICATION_BATCH_SIZE])
    return len(jobs)


async def scheduler():
    from db import AsyncSessionLocal
    from core.worker_signals import TopicWaiter

    history = set(_SOURCES)
    waiter = TopicWaiter('activity_cards')
    while True:
        waiter.clear()
        try:
            count = await run_batch(AsyncSessionLocal, history)
        except SQLAlchemyError:
            log.exception('Activity card worker could not read progress; projection jobs retained')
            count = 0
        if count:
            await asyncio.sleep(1)
        else:
            await waiter.wait(30)
