"""On-demand game ratings with independent component freshness and shared jobs."""
import asyncio
import uuid
from datetime import timedelta,timezone

from sqlalchemy import or_,select,update

from core import catalogue
from core.enrichment_retry import schedule_failure, pause_unused, retain_demand
from core.game_rating_source import GameRatingSource,PARTS
from core.game_edition_sources import edition_sources_unknown, steam_identity, steam_store
from core.game_types import capabilities
from core.game_imdb_enrichment import now,snapshot as metadata,request as admit,status as job_status
from models.catalogue import CatalogueEntity,CatalogueIdentity,MetadataSnapshot

JOB='game_ratings_job'
ATTRIBUTE = 'game_ratings'
_flights={}
_slots=asyncio.Semaphore(2)


def snapshot(kind,key):return metadata(kind,key,provider='steam')


async def app_id(db,work,identities=None):
    if not work or work.kind!='game' or not capabilities(work.attributes).searchable:return None
    if identities is None:
        identities=list(await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id==work.id,
            CatalogueIdentity.namespace=='steam.app').limit(2)))
    app=steam_identity(identities,(work.attributes or {}).get('steam_primary_app_id'))
    return app if app and int(app)<=4294967295 else None


def projection(work,app):
    value = (work.attributes or {}).get(ATTRIBUTE)
    return dict(value) if app and isinstance(value, dict) and value.get('steam_app_id') == app else None


def coverage_state(part, value):
    available = value.get('score') is not None if part == 'critic' else bool(value.get('total'))
    return 'available' if available else 'empty'


def rating_inputs(work, app):
    ratings = projection(work, app)
    if not ratings or (work.field_sources or {}).get(f'attributes.{ATTRIBUTE}') != 'steam':
        return ratings, False
    observed = (work.game_refresh_observations or {}).get(ATTRIBUTE) or {}
    if observed.get('steam_app_id') != app:
        return ratings, False
    current = now().replace(tzinfo=timezone.utc).timestamp()
    fresh = True
    for part in PARTS:
        component = observed.get(part)
        display = ratings.get(part)
        if (not component or not isinstance(display, dict) or component['content_fetched_at'] != display.get('fetched_at')
                or component['state'] != coverage_state(part, display)):
            fresh = False
            continue
        ratings[part] = {**display, 'fetched_at': component['fetched_at']}
        fresh = fresh and current < component['expires_at']
    return ratings, fresh


async def critic_fallback(db,work,identities=None):
    """Reuse locally verified critic data without provider requests."""
    from core.game_metacritic import published_review
    review = published_review(work)
    if review.get('score') is not None:
        return {'score':review['score'],'url':review['score_url'],'source':'wikidata','platform':review.get('platform')}
    value=(work.attributes or {}).get('metacritic')
    if type(value) is not int or not 0<=value<=100 or (work.field_sources or {}).get('attributes.metacritic')!='rawg':return None
    verified=any(row.namespace=='rawg.game' and row.external_id.isdecimal() and int(row.external_id)>0 for row in identities) if identities is not None else await db.scalar(
        select(CatalogueIdentity.id).where(CatalogueIdentity.entity_id==work.id,CatalogueIdentity.namespace=='rawg.game').limit(1))
    if not verified:return None
    return {'score':value,'url':None,'source':'rawg','platform':None}


async def view(db,work,*,enqueue=False,identities=None,store=None,prefetched_jobs=None,pending_admissions=None):
    owner,app=store if store is not None else await steam_store(db,work,identities)
    values, fresh = rating_inputs(owner, app)
    if not values or (values.get('critic') or {}).get('score') is None:
        fallback=await critic_fallback(db,work,identities) if work.kind=='game' and capabilities(work.attributes).searchable else None
        if fallback:values={**(values or {'steam_app_id':app}),'critic':fallback}
    if not app:
        ready=bool(values) and not edition_sources_unknown(work)
        return {'ratings':values,'status':{'state':'ready' if ready else 'unavailable','pending':False,'complete':ready}}
    if fresh:
        state = {'state': 'ready', 'pending': False, 'complete': True, 'coverage': 'complete',
                 'received': 0, 'total': None, 'error': None, 'retry_after': 2}
    elif prefetched_jobs is not None and owner.id == work.id and enqueue:
        from core.game_imdb_enrichment import defer_or_status
        previous = (owner.attributes or {}).get(ATTRIBUTE) or {}
        reset_kinds = (JOB,) if isinstance(previous, dict) and previous.get('steam_app_id') and previous['steam_app_id'] != app else ()
        state = defer_or_status(
            prefetched_jobs.get(f'steam:{JOB}'),
            kind=JOB, provider='steam', work_id=owner.id, entity_id=owner.id,
            pending_admissions=pending_admissions, reset_snapshot_kinds=reset_kinds,
        )
    else:
        previous=(owner.attributes or {}).get(ATTRIBUTE) or {}
        if enqueue and isinstance(previous,dict) and previous.get('steam_app_id') and previous['steam_app_id']!=app:
            await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='steam',MetadataSnapshot.kind==JOB,
                MetadataSnapshot.external_id==str(owner.id),MetadataSnapshot.coverage['steam_app_id'].astext.is_distinct_from(app),
                MetadataSnapshot.next_attempt_at.is_(None),or_(MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.lease_until<=now()))
                .values(expires_at=None).execution_options(synchronize_session=False))
        state=await (admit(db,owner.id,kind=JOB,provider='steam',entity_id=owner.id) if enqueue else job_status(db,owner.id,kind=JOB,provider='steam'))
    from core.game_release_dates import steam_release_projection
    return {'ratings':values,'status':state,'release':steam_release_projection(work)}


class GameRatings:
    job=JOB
    parts=PARTS
    component_prefix='game_rating_'
    source_type=GameRatingSource

    def __init__(self,factory,source=None):self.factory=factory;self.source=source or self.source_type(factory)

    def component_kind(self,part):return self.component_prefix+part

    def retention(self,part):return timedelta(days=30) if part=='critic' else timedelta(hours=6)

    async def publish_component(self, db, work, app, part, value, *, expires_at=None):
        from core.game_release_dates import KEYS
        previous = (work.attributes or {}).get(ATTRIBUTE)
        if not isinstance(previous, dict) or previous.get('steam_app_id') != app:
            previous = {'steam_app_id': app}
        content = {key: item for key, item in value.items() if key != 'fetched_at'}
        old_part = previous.get(part)
        old_part = old_part if isinstance(old_part, dict) else {}
        payload = old_part if {key: item for key, item in old_part.items() if key != 'fetched_at'} == content else value
        ratings = {**previous, part: payload}
        catalogue.merge_fields(work,{'attributes':{ATTRIBUTE:ratings,
            **{key:value[key] for key in KEYS if key in value}}},'steam')
        if (expires_at is not None and (work.attributes or {}).get(ATTRIBUTE) == ratings
                and (work.field_sources or {}).get(f'attributes.{ATTRIBUTE}') == 'steam'
                and f'attributes.{ATTRIBUTE}' not in (work.protected_fields or ())):
            observations = work.game_refresh_observations or {}
            previous_checks = observations.get(ATTRIBUTE) or {}
            if previous_checks.get('steam_app_id') != app:
                previous_checks = {'steam_app_id': app}
            work.game_refresh_observations = {**observations, ATTRIBUTE: {**previous_checks, part: {
                'content_fetched_at': payload.get('fetched_at'), 'fetched_at': value['fetched_at'],
                'expires_at': expires_at.replace(tzinfo=timezone.utc).timestamp(),
                'state': coverage_state(part, value),
            }}}

    async def run(self,work_id):
        key=(id(self.factory),self.job,work_id);task=_flights.get(key)
        if task is None:
            if len(_flights)>=64:return 'busy'
            task=asyncio.create_task(self.bounded(work_id));_flights[key]=task
            def done(finished):
                if _flights.get(key) is finished:_flights.pop(key,None)
                if not finished.cancelled():finished.exception()
            task.add_done_callback(done)
        return await asyncio.shield(task)

    async def bounded(self,work_id):
        async with _slots:return await self._run(work_id)

    async def _run(self,work_id):
        token=uuid.uuid4().hex
        async with self.factory() as db:
            job=await db.scalar(snapshot(self.job,work_id).with_for_update())
            if not job or not job.next_attempt_at or job.next_attempt_at>now() or job.lease_until and job.lease_until>now():return 'cached'
            if pause_unused(job,now()):
                await db.commit();return 'cached'
            work=await db.get(CatalogueEntity,work_id);app=await app_id(db,work)
            if not app:
                job.error_code='identity_conflict';job.next_attempt_at=None;job.expires_at=now()+timedelta(days=1)
                job.coverage={'state':'unavailable','complete':False};await db.commit();return 'unavailable'
            components={row.kind.removeprefix(self.component_prefix):row for row in await db.scalars(select(MetadataSnapshot).where(
                MetadataSnapshot.provider=='steam',MetadataSnapshot.entity_id==work_id,
                MetadataSnapshot.kind.in_([self.component_kind(part) for part in self.parts])))}
            # A failed component can retry without fetching successful siblings.
            due=[part for part in self.parts if part not in components or
                (components[part].coverage or {}).get('retry_steam_app_id',
                    (components[part].coverage or {}).get('steam_app_id'))!=app or
                (not components[part].next_attempt_at or components[part].next_attempt_at<=now()) and
                (not components[part].expires_at or components[part].expires_at<=now())]
            job.lease_token=token;job.lease_until=now()+timedelta(minutes=3);await db.commit()
        try:
            for part in due:
                try:
                    stamp=now().replace(tzinfo=timezone.utc)
                    async with asyncio.timeout(45):value=await self.source.fetch(app,part,stamp)
                    value={**value,'fetched_at':stamp.isoformat()}
                    async with self.factory() as db:
                        await catalogue.write_lock(db)
                        job=await db.scalar(snapshot(self.job,work_id).with_for_update())
                        if not job or job.lease_token!=token or job.lease_until<=now():return 'superseded'
                        work=await db.get(CatalogueEntity,work_id)
                        if await app_id(db,work)!=app:raise catalogue.IdentityConflict('Game Steam identity changed')
                        record=await db.scalar(snapshot(self.component_kind(part),work_id))
                        if not record:
                            record=MetadataSnapshot(provider='steam',kind=self.component_kind(part),external_id=str(work_id),entity_id=work_id);db.add(record)
                        record.payload=value;record.coverage={'state':'complete','complete':True,'steam_app_id':app}
                        record.fetched_at=now();record.expires_at=now()+self.retention(part)
                        record.error_code=record.next_attempt_at=None;record.attempts=0
                        await self.publish_component(db, work, app, part, value, expires_at=record.expires_at)
                        await db.commit()
                except catalogue.IdentityConflict:raise
                except Exception as error:
                    async with self.factory() as db:
                        job=await db.scalar(snapshot(self.job,work_id).with_for_update())
                        if not job or job.lease_token!=token:return 'superseded'
                        work=await db.get(CatalogueEntity,work_id)
                        if await app_id(db,work)!=app:raise catalogue.IdentityConflict('Game Steam identity changed')
                        record=await db.scalar(snapshot(self.component_kind(part),work_id))
                        if not record:
                            record=MetadataSnapshot(provider='steam',kind=self.component_kind(part),external_id=str(work_id),entity_id=work_id)
                            db.add(record)
                        previous_target=(record.coverage or {}).get('retry_steam_app_id',
                            (record.coverage or {}).get('steam_app_id'))
                        if previous_target!=app:
                            record.attempts=0;record.error_code=None
                            record.coverage={**(record.coverage or {}),'same_failure_count':0}
                        if (job.coverage or {}).get('retry_mode') is None and job.error_code==getattr(error,'code',None) and previous_target in (None,app):
                            # Legacy jobs had one shared failure counter. Keep
                            # its provider backoff when splitting components;
                            # rollout must not create a burst of fresh retries.
                            record.attempts=max(record.attempts or 0,job.attempts or 0)
                        record.coverage={**(record.coverage or {}),'retry_steam_app_id':app,'state':'partial','complete':False}
                        self.fail(record,error,work=work)
                        await db.commit()
            async with self.factory() as db:
                job=await db.scalar(snapshot(self.job,work_id).with_for_update())
                if not job or job.lease_token!=token:return 'superseded'
                records=(await db.execute(select(MetadataSnapshot.expires_at,MetadataSnapshot.next_attempt_at,
                    MetadataSnapshot.error_code,MetadataSnapshot.attempts).where(MetadataSnapshot.provider=='steam',
                    MetadataSnapshot.entity_id==work_id,MetadataSnapshot.kind.in_([self.component_kind(part) for part in self.parts])))).all()
                errors=[r for r in records if r.error_code]
                deadlines=[r.next_attempt_at for r in errors if r.next_attempt_at]
                expiry=min((r.expires_at for r in records if r.expires_at),default=None)
                if errors:
                    job.error_code=errors[0].error_code;job.attempts=max(r.attempts for r in errors)
                    job.next_attempt_at=min(deadlines) if deadlines else None
                    job.expires_at=None if deadlines else expiry
                    job.coverage=retain_demand(job,{'state':'partial','complete':False,'steam_app_id':app,
                                  'retry_mode':'background' if deadlines else 'on_demand'})
                else:
                    job.coverage=retain_demand(job,{'state':'complete','complete':True,'steam_app_id':app})
                    job.fetched_at=now();job.expires_at=expiry or now()+timedelta(hours=6)
                    job.next_attempt_at=job.error_code=None;job.attempts=0
                job.lease_token=job.lease_until=None;await db.commit()
            return 'partial' if errors else 'ready'
        except asyncio.CancelledError:
            await self.release(work_id,token);raise
        except Exception as error:
            async with self.factory() as db:
                job=await db.scalar(snapshot(self.job,work_id).with_for_update())
                if job and job.lease_token==token:
                    self.fail(job,error,work=await db.get(CatalogueEntity,work_id));job.lease_token=job.lease_until=None;await db.commit()
            return 'retry'

    @staticmethod
    def fail(job,error,*,work=None):
        code=getattr(error,'code','identity_conflict' if isinstance(error,catalogue.IdentityConflict) else 'timeout' if isinstance(error,TimeoutError) else 'ingestion_failed')
        schedule_failure(job,code,now(),work=work,retry_after=getattr(error,'retry_after',None))
        job.coverage={**(job.coverage or {}),'state':'partial','complete':False}

    async def release(self,work_id,token):
        async with self.factory() as db:
            job=await db.scalar(snapshot(self.job,work_id).with_for_update())
            if job and job.lease_token==token:
                job.lease_token=job.lease_until=None;job.next_attempt_at=now();await db.commit()

    async def tick(self):
        async with self.factory() as db:
            ids=list(await db.scalars(select(MetadataSnapshot.entity_id).where(MetadataSnapshot.provider=='steam',
                MetadataSnapshot.kind==self.job,MetadataSnapshot.next_attempt_at<=now(),
                or_(MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.lease_until<=now()))
                .order_by(MetadataSnapshot.next_attempt_at,MetadataSnapshot.id).limit(2)))
        if not ids:return False
        results = await asyncio.gather(*(self.run(work_id) for work_id in ids))
        return any(result in ('ready', 'partial', 'unavailable') for result in results)


async def scheduler():
    from db import AsyncSessionLocal
    await run_scheduler(GameRatings(AsyncSessionLocal))


async def run_scheduler(service):
    from core.worker_signals import TopicWaiter, snapshot_topic
    waiter=TopicWaiter(snapshot_topic('steam', service.job))
    try:
        while True:
            waiter.clear()
            delay=30
            try:
                if await service.tick():delay=0
            except asyncio.CancelledError:raise
            except Exception:delay=30
            if delay:
                await waiter.wait(delay)
    finally:
        tasks=[task for (scope,job,_),task in list(_flights.items()) if scope==id(service.factory) and job==service.job]
        for task in tasks:task.cancel()
        if tasks:await asyncio.gather(*tasks,return_exceptions=True)
