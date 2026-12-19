"""IGDB completion estimates, separate from recorded personal playing time."""
import asyncio
import uuid
from datetime import date,timedelta,timezone

from sqlalchemy import or_,select,update

from core import catalogue
from core.catalogue_providers import ProviderError
from core.game_browse_sources import GameBrowseSources,positive
from core.game_edition_sources import BUNDLE_EDITION, edition_sources_unknown, original_game
from core.game_imdb_enrichment import now,snapshot as metadata,request as admit,status as job_status
from core.game_release_dates import bounds
from core.game_types import capabilities
from models.catalogue import CatalogueEntity,CatalogueIdentity,MetadataSnapshot

JOB='game_estimate_job'
COMPONENT='game_time_to_beat'
FIELDS={'main_story_seconds':'hastily','main_sides_seconds':'normally','completionist_seconds':'completely'}
ATTRIBUTE = 'completion_estimates'
_flights={}
_slots=asyncio.Semaphore(2)


def snapshot(kind,work_id):return metadata(kind,work_id,provider='igdb')


async def primary_id(db,work,identities=None):
    if work.kind!='game' or not capabilities(work.attributes).searchable:return None
    ids=({row.external_id for row in identities if row.namespace=='igdb.game'} if identities is not None else
         set(await db.scalars(select(CatalogueIdentity.external_id).where(
             CatalogueIdentity.entity_id==work.id,CatalogueIdentity.namespace=='igdb.game'))))
    primary=str((work.attributes or {}).get('igdb_id') or '')
    native=primary if primary in ids else next(iter(ids)) if len(ids)==1 and not primary else None
    return native if native and native.isdecimal() and positive(int(native)) else None


def normalized(rows,native):
    if not isinstance(rows,list) or len(rows)>1:raise ProviderError('bad_response')
    values={key:None for key in FIELDS}
    result={'source':'igdb','source_game_id':str(native),'source_record_id':None,'samples':None,**values}
    if not rows:return result
    row=rows[0]
    if not isinstance(row,dict) or type(row.get('game_id')) is not int or row['game_id']!=int(native) or not positive(row.get('id')):
        raise ProviderError('bad_response')
    result['source_record_id']=str(row['id'])
    for target,field in FIELDS.items():
        value=row.get(field)
        if value is not None and (type(value) is not int or value<0):raise ProviderError('bad_response')
        result[target]=value or None  # Source zeros are unavailable estimates.
    samples=row.get('count')
    if samples is not None and (type(samples) is not int or samples<0):raise ProviderError('bad_response')
    result['samples']=samples
    return result


def projection(work,native):
    value=(work.attributes or {}).get(ATTRIBUTE)
    if not isinstance(value,dict) or value.get('source_game_id')!=native:return None
    return {**{key:value.get(key) for key in ('source','source_game_id','source_record_id','samples','fetched_at')},
        **{key:value.get(key) if type(value.get(key)) is int and value[key]>0 else None for key in FIELDS}}


def estimate_inputs(work, native):
    values = projection(work, native)
    if not values or (work.field_sources or {}).get(f'attributes.{ATTRIBUTE}') != 'igdb':
        return values, None
    observed = (work.game_refresh_observations or {}).get(ATTRIBUTE)
    if (observed and observed['source_game_id'] == values['source_game_id']
            and observed['content_fetched_at'] == values['fetched_at']
            and observed['state'] == ('available' if any(values[key] for key in FIELDS) else 'empty')):
        return {**values, 'fetched_at': observed['fetched_at']}, observed
    return values, None


async def estimate_status(db, work, native, enqueue, observed):
    from core.local_authority import is_local
    if is_local('igdb'):
        has_values = bool(projection(work, native))
        return {'state': 'ready' if has_values else 'unavailable', 'pending': False, 'complete': has_values,
                'coverage': 'complete' if has_values else 'unknown', 'received': 1 if has_values else 0,
                'total': 1 if has_values else 0, 'error': None, 'retry_after': 0}
    if observed and now().replace(tzinfo=timezone.utc).timestamp() < observed['expires_at']:
        return {'state': 'ready', 'pending': False, 'complete': True, 'coverage': 'complete',
                'received': observed['received'], 'total': observed['received'], 'error': None, 'retry_after': 2}
    previous=(work.attributes or {}).get(ATTRIBUTE) or {}
    if enqueue and isinstance(previous,dict) and previous.get('source_game_id') and previous['source_game_id']!=native:
        await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='igdb',MetadataSnapshot.kind==JOB,
            MetadataSnapshot.external_id==str(work.id),MetadataSnapshot.coverage['source_game_id'].astext!=native,
            MetadataSnapshot.next_attempt_at.is_(None),
            or_(MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.lease_until<=now())).values(expires_at=None))
    return await (admit(db,work.id,kind=JOB,provider='igdb',entity_id=work.id) if enqueue else job_status(db,work.id,kind=JOB,provider='igdb'))


def publish_estimates(work, values, stamp, expiry, received):
    previous = (work.attributes or {}).get(ATTRIBUTE)
    fetched_at = stamp.replace(tzinfo=timezone.utc).isoformat()
    if isinstance(previous, dict) and {key: value for key, value in previous.items() if key != 'fetched_at'} == values:
        # Keep the display record stable when just the successful check time changed.
        payload = previous
    else:
        payload = {**values, 'fetched_at': fetched_at}
    catalogue.merge_fields(work, {'attributes': {ATTRIBUTE: payload}}, 'igdb')
    if ((work.attributes or {}).get(ATTRIBUTE) == payload
            and (work.field_sources or {}).get(f'attributes.{ATTRIBUTE}') == 'igdb'
            and f'attributes.{ATTRIBUTE}' not in (work.protected_fields or ())):
        work.game_refresh_observations = {**(work.game_refresh_observations or {}), ATTRIBUTE: {
            'source_game_id': values['source_game_id'], 'content_fetched_at': payload.get('fetched_at'),
            'state': 'available' if any(values[key] for key in FIELDS) else 'empty', 'received': received,
            'fetched_at': fetched_at, 'expires_at': expiry.replace(tzinfo=timezone.utc).timestamp(),
        }}
    return {**values, 'fetched_at': fetched_at}


def refresh_interval(work, complete, today):
    interval = bounds(work.attributes or {})
    if interval:
        first, last = (date.fromisoformat(value) for value in interval)
        recent_start, recent_end = today - timedelta(days=90), today + timedelta(days=30)
        if recent_start <= first <= last <= recent_end:
            return timedelta(days=7 if complete else 2)
        if last < recent_start or first > recent_end:
            return timedelta(days=30 if complete else 7)
    return timedelta(days=14 if complete else 7)


async def view(db,work,*,enqueue=False,identities=None):
    edition_id = (work.attributes or {}).get(BUNDLE_EDITION)
    if edition_id:
        edition = await db.get(CatalogueEntity,edition_id)
        if edition is not None:
            work, identities = edition, None
    native=await primary_id(db,work,identities)
    if not native:return {'estimates':None,'status':{'state':'unavailable','pending':False,'complete':False}}
    values, observed = estimate_inputs(work, native)
    has_own_result=values is not None
    state=await estimate_status(db, work, native, enqueue, observed)
    if values and any(values[key] for key in FIELDS):
        return {'estimates':values,'status':state}

    original=await original_game(db,work)
    original_id=await primary_id(db,original) if original else None
    if original_id and original_id!=native:
        fallback, original_observed = estimate_inputs(original, original_id)
        if fallback and any(fallback[key] for key in FIELDS):
            values=fallback
        # Let a cold edition check its own ID first. Once an empty result is
        # known, share any pending refresh with the original game's page.
        if state['complete'] or has_own_result:
            original_state=await estimate_status(db, original, original_id, enqueue, original_observed)
            if original_state['pending'] and not state['pending']:
                state=original_state
    if not state['pending'] and not (values and any(values[key] for key in FIELDS)) and edition_sources_unknown(work):
        state={**state,'state':'unavailable','complete':False}
    return {'estimates':values,'status':state}


class GameTimeToBeat:
    def __init__(self,sessions,*,source=None):
        self.sessions=sessions;self.source=source or GameBrowseSources(sessions)

    async def run(self,work_id):
        key=(id(self.sessions),work_id);task=_flights.get(key)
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
        async with self.sessions() as db:
            job=await db.scalar(snapshot(JOB,work_id).with_for_update())
            if not job or not job.next_attempt_at or job.next_attempt_at>now() or job.lease_until and job.lease_until>now():return 'cached'
            work=await db.get(CatalogueEntity,work_id)
            native=await primary_id(db,work) if work else None
            if not native:
                job.error_code='identity_conflict';job.next_attempt_at=None;job.expires_at=now()+timedelta(days=1)
                job.coverage={'state':'unavailable','complete':False};await db.commit();return 'unavailable'
            job.lease_token=token;job.lease_until=now()+timedelta(minutes=2);await db.commit()
        try:
            async with asyncio.timeout(60):
                rows=await self.source.igdb('game_time_to_beats',
                    f'fields id,game_id,hastily,normally,completely,count; where game_id={int(native)}; limit 2;')
            stamp=now()
            values=normalized(rows,native)
            async with self.sessions() as db:
                await catalogue.write_lock(db)
                job=await db.scalar(snapshot(JOB,work_id).with_for_update())
                if not job or job.lease_token!=token:return 'superseded'
                work=await db.get(CatalogueEntity,work_id)
                if not work or await primary_id(db,work)!=native:raise catalogue.IdentityConflict('Game identity changed')
                component=await db.scalar(snapshot(COMPONENT,work_id))
                if not component:
                    component=MetadataSnapshot(provider='igdb',kind=COMPONENT,external_id=str(work_id),entity_id=work_id);db.add(component)
                complete=any(values[key] is not None for key in FIELDS)
                expiry=now()+refresh_interval(work, complete, stamp.date())
                values=publish_estimates(work, values, stamp, expiry, len(rows))
                component.payload=values;component.coverage={'state':'available' if complete else 'empty','complete':True}
                component.fetched_at=now();component.expires_at=expiry
                job.coverage={'state':'complete','complete':True,'received':len(rows),'total':len(rows),'source_game_id':native}
                job.fetched_at=now();job.expires_at=expiry;job.attempts=0
                job.error_code=job.next_attempt_at=job.lease_token=job.lease_until=None
                await db.commit();return 'ready'
        except asyncio.CancelledError:
            await self.release(work_id,token);raise
        except Exception as error:
            async with self.sessions() as db:
                job=await db.scalar(snapshot(JOB,work_id).with_for_update())
                if job and job.lease_token==token:
                    job.attempts+=1;job.error_code=getattr(error,'code','identity_conflict' if isinstance(error,catalogue.IdentityConflict) else 'timeout' if isinstance(error,TimeoutError) else 'ingestion_failed')
                    delay=getattr(error,'retry_after',None) or min(3600,60*2**min(job.attempts-1,6))
                    job.next_attempt_at=now()+timedelta(seconds=min(3600,max(1,delay)))
                    job.lease_token=job.lease_until=None;await db.commit()
            return 'retry'

    async def release(self,work_id,token):
        async with self.sessions() as db:
            job=await db.scalar(snapshot(JOB,work_id).with_for_update())
            if job and job.lease_token==token:
                job.lease_token=job.lease_until=None;job.next_attempt_at=now();await db.commit()

    async def tick(self):
        from core.local_authority import is_local
        if is_local('igdb'):
            return False
        async with self.sessions() as db:
            ids=list(await db.scalars(select(MetadataSnapshot.entity_id).where(MetadataSnapshot.provider=='igdb',
                MetadataSnapshot.kind==JOB,MetadataSnapshot.next_attempt_at<=now(),
                or_(MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.lease_until<=now()))
                .order_by(MetadataSnapshot.next_attempt_at,MetadataSnapshot.id).limit(2)))
        if not ids:return False
        results = await asyncio.gather(*(self.run(work_id) for work_id in ids))
        return any(result in ('ready', 'partial', 'unavailable') for result in results)


async def scheduler():
    from db import AsyncSessionLocal
    from core.local_authority import is_local
    from core.worker_signals import TopicWaiter, snapshot_topic
    service=GameTimeToBeat(AsyncSessionLocal)
    waiter=TopicWaiter(snapshot_topic('igdb', JOB))
    try:
        while True:
            waiter.clear()
            delay=300 if is_local('igdb') else 30
            try:
                if await service.tick():delay=0
            except asyncio.CancelledError:raise
            except Exception:delay=30
            if delay:
                await waiter.wait(delay)
    finally:
        tasks=[task for (scope,_),task in list(_flights.items()) if scope==id(AsyncSessionLocal)]
        for task in tasks:task.cancel()
        if tasks:await asyncio.gather(*tasks,return_exceptions=True)
