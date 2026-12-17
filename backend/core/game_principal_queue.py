"""Durable local credit refreshes. The queue is separate from live IMDb demand."""
import asyncio
import logging
from datetime import timedelta

from sqlalchemy import String, cast, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert

from core import catalogue, worker_signals
from core.game_imdb_enrichment import GameIMDbEnrichment, JOB, now, snapshot
from core.game_imdb_snapshot import fresh_principal_generation
from models.catalogue import CatalogueIdentity as Identity, MetadataSnapshot as Snapshot
from models.game_mapping import GameMappingReference as Reference

KIND = 'game_principal_queue'
TOPIC = worker_signals.snapshot_topic('imdb', KIND)
log = logging.getLogger(__name__)


async def enqueue(db, work_ids):
    ids = sorted(set(work_ids))
    if not ids:
        return
    stamp = now()
    stmt = insert(Snapshot).values([dict(provider='imdb', kind=KIND, external_id=str(w),
        entity_id=w, next_attempt_at=stamp) for w in ids])
    await db.execute(stmt.on_conflict_do_update(constraint='uq_catalogue_snapshot',
        set_={'next_attempt_at': stamp, 'attempts': 0}))
    await worker_signals.notify(db, TOPIC, pg=True)


async def recover(factory):
    """One set-based safety check for bindings without published credits."""
    async with factory.begin() as db:
        work = Identity.entity_id
        key = cast(work, String)
        missing = select(work, key).join(Reference, (Reference.native == Identity.external_id)
            & Reference.generation.in_(fresh_principal_generation())).outerjoin(Snapshot,
            (Snapshot.provider == 'imdb') & (Snapshot.kind == JOB) & (Snapshot.external_id == key)
        ).where(Identity.namespace == 'imdb.title',
            func.coalesce(Identity.evidence['mapping_state'].astext, 'active') == 'active',
            or_(Snapshot.coverage['principal_generation'].astext.is_(None),
                func.coalesce(Snapshot.coverage['principal_title'].astext,
                    Snapshot.payload['title_id'].astext, Identity.external_id) != Identity.external_id))
        stmt = insert(Snapshot).from_select(['entity_id','external_id','provider','kind','next_attempt_at'],
            missing.add_columns(literal('imdb'), literal(KIND), literal(now())), include_defaults=False)
        result = await db.execute(stmt.on_conflict_do_nothing(constraint='uq_catalogue_snapshot'))
        if result.rowcount:
            await worker_signals.notify(db, TOPIC, pg=True)
        return result.rowcount


LOOKUP_CHUNK_SIZE = 100


async def fetch_principal_references(sessions, title_ids, *, generation: str, chunk_size: int = LOOKUP_CHUNK_SIZE) -> dict[str, dict]:
    """Batch-fetch IMDb principal references in chunks <= 100 to stay below lookup()'s 101-row limit."""
    from core.game_mapping_index import lookup

    unique_ids = sorted(set(title_ids))
    step = max(1, min(LOOKUP_CHUNK_SIZE, int(chunk_size)))
    refs_by_title: dict[str, dict] = {}
    for offset in range(0, len(unique_ids), step):
        chunk = set(unique_ids[offset:offset + step])
        refs_list = await lookup(
            sessions,
            'imdb',
            natives=chunk,
            include_principals=True,
        )
        for row in refs_list:
            if row.get('generation') == generation:
                refs_by_title[row['native']] = row
    return refs_by_title


async def drain(service, limit=50):
    factory = service.sessions
    async with factory() as db:
        # Probe the partial due index first. An idle turn never scans bindings.
        jobs = (await db.execute(select(Snapshot.id, Snapshot.entity_id, Snapshot.next_attempt_at)
            .where(Snapshot.provider == 'imdb', Snapshot.kind == KIND, Snapshot.next_attempt_at <= now())
            .order_by(Snapshot.next_attempt_at, Snapshot.id).limit(limit))).all()
        if not jobs:
            return 0
        generation = await db.scalar(fresh_principal_generation())
        if not generation:
            return 0
        bindings = {work: (title, revision) for work, title, revision in await db.execute(
            select(Identity.entity_id, Identity.external_id, Identity.evidence['evidence_revision'].astext)
            .where(Identity.namespace == 'imdb.title', Identity.entity_id.in_([j.entity_id for j in jobs]),
                func.coalesce(Identity.evidence['mapping_state'].astext, 'active') == 'active'))}
    refs = await fetch_principal_references(factory, [v[0] for v in bindings.values()], generation=generation)
    completed = 0
    for queue_id, work, due in jobs:
        title, revision = bindings.get(work, (None, None))
        async with factory.begin() as db:
            await catalogue.write_lock(db)
            queued = await db.scalar(select(Snapshot).where(Snapshot.id == queue_id,
                Snapshot.next_attempt_at == due).with_for_update(skip_locked=True))
            if queued is None:
                continue
            if title not in refs:
                if generation != await db.scalar(fresh_principal_generation()):
                    break
                # A returning title or a reactivated binding queues a new job.
                # No data is retired on a missing reference.
                await db.delete(queued)
                completed += 1
                continue
            job = await db.scalar(snapshot(JOB, work).with_for_update())
            if job and job.lease_until and job.lease_until > now():
                queued.next_attempt_at = min(job.lease_until, now() + timedelta(seconds=30))
                continue
            if job is None:
                job = Snapshot(provider='imdb', kind=JOB, external_id=str(work), entity_id=work,
                    payload={'state': 'mapped', 'complete': True, 'title_id': title},
                    coverage={'state': 'mapped', 'mapping_complete': True}, fetched_at=now())
                db.add(job)
            try:
                async with db.begin_nested():
                    changed = await service.apply_principals(db, job, title, revision, refs[title])
                    if changed is None:
                        # The generation or binding moved between lookup and lock.
                        queued.next_attempt_at = now() + timedelta(seconds=30)
                        continue
            except catalogue.IdentityConflict:
                queued.attempts += 1
                queued.next_attempt_at = now() + timedelta(minutes=min(1440, 2 ** min(queued.attempts, 11)))
                queued.error_code = 'identity_conflict'
                continue
            await db.delete(queued)
            engine = db.bind
        if changed:
            from core.game_credit_updates import published
            published(engine, work)
        completed += 1
    return completed


async def scheduler():
    from db import AsyncSessionLocal
    service = GameIMDbEnrichment(AsyncSessionLocal)
    waiter = worker_signals.TopicWaiter(TOPIC)
    while True:
        waiter.clear()
        try:
            if await drain(service):
                await asyncio.sleep(.05)
                continue
        except Exception:
            log.exception('Could not refresh queued local IMDb credits')
        await waiter.wait(60)
