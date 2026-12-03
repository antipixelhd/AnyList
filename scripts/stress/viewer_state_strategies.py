"""Disposable comparison of notification work and prebuilt account document delivery."""

import asyncio
import gzip
import json
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fixture import check_environment
from load import percentiles
from viewer_state_components import json_bytes
from viewer_state_prepared import PREPARE

EMPTY = {'pending': 0, 'results': [], 'outbound': []}
EXISTS = """
SELECT EXISTS (SELECT 1 FROM tracking_reviews WHERE user_id = :id AND dismissed_at IS NULL)
    OR EXISTS (SELECT 1 FROM sync_jobs WHERE user_id = :id AND status = 'failed')
    OR EXISTS (SELECT 1 FROM netflix_import_sessions WHERE user_id = :id AND expires_at > statement_timestamp()
                   AND status IN ('preparing', 'review', 'committing', 'failed'))
"""
CHECK_REVISION = """
SELECT p.revision, CASE WHEN p.revision <> :known THEN p.payload END AS payload
FROM users u JOIN viewer_state_probe p ON p.user_id = u.id
WHERE u.id = :id AND u.session_version = :session
"""


async def timed(db, function, count=30, width=1):
    observations = []

    async def once():
        started = time.perf_counter()
        async with db() as session:
            result = await function(session)
        observations.append(time.perf_counter()-started)
        return result

    started = time.perf_counter()
    result = None
    for _ in range(count):
        result, *_ = await asyncio.gather(*(once() for _ in range(width)))
    return result, {'samples': len(observations), 'latency_seconds': percentiles(observations),
                    'ops_per_second': round(len(observations)/(time.perf_counter()-started), 1)}


async def notifications():
    from core.notification_feed import notification_feed
    from db import AsyncSessionLocal, engine
    from models import User
    from models.base import CollectionSource
    from models.netflix_import import NetflixImportSession
    from models.sync import SyncJob, SyncStatus
    from models.tracking import SyncReview
    from sqlalchemy import event, select, text

    counts = Counter()
    def count(conn, cursor, statement, params, context, many):
        counts['statements'] += 1

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with AsyncSessionLocal() as db:
        accounts = dict((await db.execute(select(User.username, User.id).where(
            User.username.in_(tuple(f'stress-{i:04}' for i in range(10, 15)))))).all())
        ids = dict(zip(('empty', 'review', 'auth_failure', 'recovered', 'import'),
                       (accounts[f'stress-{i:04}'] for i in range(10, 15)), strict=True))
    # Keep the notification cases transactional and roll them back after measuring.
    async with engine.connect() as conn, conn.begin() as transaction:
        from sqlalchemy.ext.asyncio import async_sessionmaker
        sessions = async_sessionmaker(conn, expire_on_commit=False)
        async with sessions() as db:
            db.add_all([
                SyncReview(user_id=ids['review'], kind='conflict', state='pending', message='Fixture conflict'),
                SyncJob(user_id=ids['auth_failure'], source=CollectionSource.trakt, status=SyncStatus.failed,
                        error_message='401 Unauthorized', updated_at=now),
                SyncJob(user_id=ids['recovered'], source=CollectionSource.trakt, status=SyncStatus.failed,
                        error_message='401 Unauthorized', updated_at=now-timedelta(hours=1)),
                SyncJob(user_id=ids['recovered'], source=CollectionSource.trakt, status=SyncStatus.completed, updated_at=now),
                NetflixImportSession(id='viewer-state-fixture-draft', user_id=ids['import'], status='review',
                                     expires_at=now+timedelta(days=1)),
            ])
            await db.flush()
        notice_results = {}
        event.listen(engine.sync_engine, 'before_cursor_execute', count)
        try:
            async with sessions() as db:
                await db.execute(text('CREATE TEMP TABLE prepared_notice (user_id integer PRIMARY KEY, payload jsonb)'))
                for case, identifier in ids.items():
                    async def live(session, identifier=identifier):
                        return await notification_feed(session, identifier, None)

                    async def guarded(session, identifier=identifier, live=live):
                        return await live(session) if await session.scalar(text(EXISTS), {'id': identifier}) else EMPTY

                    expected = json.loads(json_bytes(await live(db)))
                    # Preserve the three non-empty cases and the recovery boundary.
                    assert bool(expected['results']) == (case not in ('empty', 'recovered')), (case, expected)
                    await db.execute(text('INSERT INTO prepared_notice VALUES (:id, CAST(:payload AS jsonb))'),
                                     {'id': identifier, 'payload': json_bytes(expected).decode()})

                    async def prepared(session, identifier=identifier):
                        return await session.scalar(text('SELECT payload FROM prepared_notice WHERE user_id=:id'),
                                                    {'id': identifier})

                    cases = notice_results[case] = {}
                    for label, fn in [('live', live), ('guarded', guarded), ('prepared', prepared)]:
                        counts.clear()
                        samples = []
                        for _ in range(60):
                            started = time.perf_counter()
                            actual = await fn(db)
                            samples.append(time.perf_counter()-started)
                            assert json.loads(json_bytes(actual)) == expected
                        cases[label] = {'seconds': percentiles(samples), 'statements': counts['statements']//60,
                                        'payload_gzip': len(gzip.compress(json_bytes(expected), mtime=0))}
        finally:
            event.remove(engine.sync_engine, 'before_cursor_execute', count)
            await transaction.rollback()
    return notice_results


async def prepared_state():
    from db import AsyncSessionLocal
    from sqlalchemy import text

    async with AsyncSessionLocal.begin() as db:
        await db.execute(text("""CREATE TABLE viewer_state_probe (
            user_id integer PRIMARY KEY, revision bigint NOT NULL, payload jsonb NOT NULL
        )"""))
        await db.execute(text(PREPARE))
        await db.execute(text("""CREATE TABLE viewer_entry_probe (
            user_id integer, media_id integer, payload jsonb, PRIMARY KEY(user_id, media_id)
        )"""))
        await db.execute(text("""INSERT INTO viewer_entry_probe
            SELECT s.user_id, (entry->>0)::int, entry
            FROM viewer_state_probe s
            CROSS JOIN LATERAL jsonb_array_elements(s.payload->'index') AS entry"""))
        accounts = (await db.execute(text("""SELECT id, session_version, username FROM users
            WHERE username IN ('stress-0000','stress-0001','stress-0002') ORDER BY username"""))).all()

    answers = {}
    try:
        for account in accounts[:2]:
            params = {'id': account.id, 'session': account.session_version, 'known': 1}

            async def conditional(session, params=params):
                return (await session.execute(text(CHECK_REVISION), params)).one()

            params_full = {**params, 'known': -1}
            async def full(session, params_full=params_full):
                return (await session.execute(text(CHECK_REVISION), params_full)).one()

            data = answers[account.username] = {}
            for width in (1, 12):
                existing, same = await timed(AsyncSessionLocal, conditional, width=width)
                loaded, fresh = await timed(AsyncSessionLocal, full, width=width)
                assert existing.payload is None and existing.revision == loaded.revision == 1
                assert loaded.payload['index']
                data[str(width)] = {'unchanged': same, 'load': fresh}
            data['gzip'] = len(gzip.compress(json_bytes(loaded.payload), compresslevel=6, mtime=0))
            # Compare a transactional single-row JSON change with rebuilding this whole account.
            async with AsyncSessionLocal() as db:
                entry_id = loaded.payload['index'][0][0]
                updates = {
                    'whole_document': """UPDATE viewer_state_probe SET revision=revision+1,
                        payload=jsonb_set(payload,'{index,0,3}', '8.5') WHERE user_id=:id""",
                    'indexed_partition': """WITH changed AS (
                        UPDATE viewer_entry_probe SET payload=jsonb_set(payload,'{3}', '8.5')
                        WHERE user_id=:id AND media_id=:entry RETURNING 1
                    ) UPDATE viewer_state_probe SET revision=revision+1
                        WHERE user_id=:id AND EXISTS (SELECT 1 FROM changed)""",
                }
                data['publication_plans'] = {}
                for label, statement in updates.items():
                    async with db.begin_nested() as example:
                        plan = (await db.execute(text('EXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON) '+statement),
                                                 {**params, 'entry': entry_id})).scalar_one()[0]
                        data['publication_plans'][label] = plan
                        await example.rollback()
                await db.rollback()
                start = time.perf_counter()
                await db.execute(text(updates['whole_document']), params)
                await db.commit()
                data['single_change_ms'] = (time.perf_counter()-start)*1000
                after = await conditional(db)
                assert after.revision == 2 and after.payload['index'][0][0] == entry_id
                assert after.payload['index'][0][3] == 8.5
                assert (await db.execute(text(CHECK_REVISION), {**params, 'session': params['session']+1})).one_or_none() is None
                other = (await db.execute(text(CHECK_REVISION),
                         {'id': accounts[2].id, 'session': accounts[2].session_version, 'known': -1})).one()
                assert other.revision == 1 and other.payload['index'] != after.payload['index']
        return answers
    finally:
        async with AsyncSessionLocal.begin() as db:
            await db.execute(text('DROP TABLE viewer_entry_probe'))
            await db.execute(text('DROP TABLE viewer_state_probe'))


async def main(path):
    check_environment()
    report = {'notification_projections': await notifications(), 'prepared_documents': await prepared_state()}
    path.write_text(json.dumps(report, indent=2))


if __name__ == '__main__':
    asyncio.run(main(Path(sys.argv[1])))
