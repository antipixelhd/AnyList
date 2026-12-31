"""Demand-driven game credits with durable page progress and shared leases."""
import asyncio
import uuid
import logging
import os
from weakref import WeakKeyDictionary
from datetime import datetime, timedelta, timezone
from time import monotonic

from sqlalchemy import Integer, case, cast, delete, event, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from core import catalogue
from core.catalogue_providers import ProviderError
from core.config import settings
from core.enrichment_retry import (CONTENT_FAILURES, content_recheck, schedule_failure,
    requested_coverage, pause_unused, retain_demand, release_context)
from core.game_imdb_bindings import GameIMDbBindings, context
from core.game_imdb_projection import credit_document
from core.game_imdb_snapshot import DATASET, FALLBACK_ERRORS, title_reference
from models.catalogue import CatalogueCredit, CatalogueIdentity, CharacterPerformance, MetadataSnapshot

JOB='game_credit_job'
COMPONENT='game_credits'
PAGE='game_credit_page'
ACCESS='game_credit_access'
CREDIT_OBSERVATION = 'imdb_credits'
DATASET_RETRY_LIMIT = 3
DATASET_RECHECK_LIMIT = timedelta(days=30)
_flights={}
_slots=asyncio.Semaphore(max(1, int(os.environ.get('GAME_IMDB_WORKERS', '2'))))
_wakeups=WeakKeyDictionary()
log=logging.getLogger(__name__)


def principal_coverage(job):
    return {k: v for k, v in (job.coverage or {}).items() if k.startswith('principal_')}


def _wake_committed(_session):
    wake=_wakeups.get(asyncio.get_running_loop())
    if wake is not None:wake.set()


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def snapshot(kind,key,*,provider='imdb'):
    return select(MetadataSnapshot).where(MetadataSnapshot.provider==provider,
        MetadataSnapshot.kind==kind,MetadataSnapshot.external_id==str(key))


def prepared_overview_status(work, identities, active_dataset=None):
    from core.game_title_match import SUPPORTED_VERSIONS
    from core.game_types import capabilities

    observed = (work.game_refresh_observations or {}).get(CREDIT_OBSERVATION)
    if (not observed or observed['expires_at'] <= now().replace(tzinfo=timezone.utc).timestamp()
            or observed['access_revision'] != settings.imdb_title_credit_access_revision
            or not capabilities(work.attributes).searchable):
        return None
    titles = [row for row in identities if row.namespace == 'imdb.title']
    roots = {row.external_id for row in identities if row.namespace == 'igdb.game'}
    native = (work.attributes or {}).get('igdb_id')
    if observed['igdb_id'] not in roots or (str(native) != observed['igdb_id'] if native is not None else len(roots) != 1):
        return None
    if observed.get('dataset_generation'):
        if not titles and active_dataset == observed['dataset_generation'] and work.updated_at.isoformat() == observed['local_revision']:
            return {'state': 'ready', 'pending': False, 'complete': False, 'coverage': 'unmapped',
                    'received': 0, 'total': None, 'error': None, 'retry_after': 2}
        return None
    if len(titles) != 1:
        return None
    binding = titles[0]
    proof = binding.evidence or {}
    if (binding.external_id != observed['imdb_id'] or binding.source not in ('reviewed', 'matched', 'wikidata')
            or proof.get('mapping_state') not in (None, 'active') or proof.get('title_type') != 'videoGame'
            or binding.source == 'matched' and proof.get('matcher_version') not in SUPPORTED_VERSIONS
            or proof.get('evidence_revision') != observed['binding_revision']
            or proof.get('igdb_id') != observed['igdb_id']):
        return None
    return {'state': 'ready', 'pending': False, 'complete': True, 'coverage': 'complete',
            'received': observed['received'], 'total': observed['total'], 'error': None, 'retry_after': 2}


def unmapped_status():
    return {'state':'ready','pending':False,'complete':False,'coverage':'unmapped',
            'received':0,'total':None,'error':None,'retry_after':2}


def has_title(work_id):
    return select(CatalogueIdentity.id).where(CatalogueIdentity.entity_id==work_id,
        CatalogueIdentity.namespace=='imdb.title').exists()


async def request(db,work_id,*,kind=JOB,entity_id=None,provider='imdb'):
    """Cheap admission only; provider work stays off the request path."""
    stamp=now()
    row=await header(db,work_id,kind=kind,provider=provider)
    if kind == JOB and provider == 'imdb' and not (row.has_title if row else await db.scalar(select(has_title(work_id)))):
        from core.game_imdb_bindings import shared_editions
        shared = (await db.execute(shared_editions(work_id))).one_or_none()
        if shared:
            return await request(db, shared.owner_id)
        # A visit cannot create, promote or restart an identity search.
        return unmapped_status()
    view=status_view(row)
    from core.game_work import demand, job_key
    if kind == JOB and provider == 'imdb' and row and row.access_revision and not view['pending']:
        if row.access_revision == settings.imdb_title_credit_access_revision:
            return usable_credit_status(row, view)
        await demand(db, job_key(provider, kind, work_id), reset=True)
        await retry_unmapped(db, work_id)
        return await status(db, work_id)
    mapped = kind == JOB and provider == 'imdb' and row and row.coverage == 'mapped'
    if mapped or not row or view['pending'] or not row.expires_at or row.expires_at <= stamp:
        await demand(db, job_key(provider, kind, work_id),reset=not row or not view['pending'])
    if kind==JOB and provider=='imdb' and row and row.coverage=='unmapped' and not view['pending']:
        # A later automatic/person discovery may have supplied the missing
        # identity since this negative job was cached. Recover existing jobs
        # without querying providers or disturbing active/usable collections.
        from core.game_imdb_bindings import verified_bindings
        bindings=verified_bindings().subquery()
        if await db.scalar(select(bindings.c.work_id).where(bindings.c.work_id==work_id)):
            await retry_unmapped(db,work_id)
            return await status(db,work_id)
    if row and (row.next_attempt_at or row.lease_until and row.lease_until>stamp
                or not mapped and row.expires_at and row.expires_at>stamp):
        if row.next_attempt_at and (not row.requested_at or row.requested_at< (stamp-timedelta(days=1)).isoformat()):
            await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider==provider,
                MetadataSnapshot.kind==kind,MetadataSnapshot.external_id==str(work_id)).values(
                    coverage=MetadataSnapshot.coverage.op('||')(requested_coverage(stamp))))
        return usable_credit_status(row, view)
    statement=insert(MetadataSnapshot).values(provider=provider,kind=kind,external_id=str(work_id),
        entity_id=entity_id if entity_id is not None else work_id,next_attempt_at=stamp,coverage=requested_coverage(stamp))
    await db.execute(statement.on_conflict_do_update(
        constraint='uq_catalogue_snapshot',set_={'next_attempt_at':stamp,
            'coverage':MetadataSnapshot.coverage.op('||')(requested_coverage(stamp))},where=(
            MetadataSnapshot.next_attempt_at.is_(None)
            & or_(MetadataSnapshot.expires_at.is_(None),MetadataSnapshot.expires_at<=stamp,
                  (MetadataSnapshot.coverage['state'].astext=='mapped') if mapped else False)
            & or_(MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.lease_until<=stamp))))
    # Wake only after publication: a scan before commit can miss the new job
    # and otherwise put the idle worker straight back into its sleep.
    from core import worker_signals
    await worker_signals.notify(db, worker_signals.snapshot_topic(provider, kind))
    if kind==JOB and provider=='imdb':
        event.listen(db.sync_session,'after_commit',_wake_committed,once=True)
    return {**view,'state':'pending','pending':True,'complete':False,'error':None,'retry_after':2}


async def retry_unmapped(db,work_id):
    await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='imdb',
        MetadataSnapshot.kind==JOB,MetadataSnapshot.external_id==str(work_id),
        or_(MetadataSnapshot.coverage['state'].astext.in_(('unmapped','unresolved')),
            MetadataSnapshot.coverage['retry_mode'].astext=='on_demand'),MetadataSnapshot.next_attempt_at.is_(None),
        or_(MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.lease_until<=now()))
        .values(payload={},coverage={},expires_at=None,next_attempt_at=now(),error_code=None,attempts=0,
            lease_token=None,lease_until=None)
        .execution_options(synchronize_session=False))
    from core import worker_signals
    await worker_signals.notify(db, worker_signals.snapshot_topic('imdb', JOB))


async def header(db,work_id,*,kind=JOB,provider='imdb'):
    dataset_status = ()
    if kind == JOB and provider == 'imdb':
        dataset_status = (case((MetadataSnapshot.error_code.in_(FALLBACK_ERRORS)
            & MetadataSnapshot.coverage['principal_generation'].astext.is_not(None),
            active_principals(work_id)), else_=False).label('usable_principals'),
            MetadataSnapshot.coverage['access_revision'].as_integer().label('access_revision'),
            has_title(work_id).label('has_title'))
    projection_status = ((MetadataSnapshot.payload['projection_only'].as_boolean().label('projection_only'),)
        if kind == 'game_person_job' and provider == 'imdb' else ())
    return (await db.execute(snapshot(kind,work_id,provider=provider).with_only_columns(
        MetadataSnapshot.coverage['state'].astext.label('coverage'),
        MetadataSnapshot.coverage['complete'].as_boolean().label('complete'),
        MetadataSnapshot.coverage['received'].as_integer().label('received'),
        MetadataSnapshot.coverage['total'].as_integer().label('total'),
        MetadataSnapshot.coverage['requested_at'].astext.label('requested_at'),
        MetadataSnapshot.lease_until,MetadataSnapshot.next_attempt_at,MetadataSnapshot.error_code,
        MetadataSnapshot.expires_at, *dataset_status, *projection_status))).one_or_none()


def active_principals(work_id):
    return select(CatalogueCredit.id).where(CatalogueCredit.work_id == work_id,
        CatalogueCredit.provider == DATASET,
        CatalogueCredit.attributes['source_active'].as_boolean().is_distinct_from(False)).exists()


def status_view(row):
    if not row:return {'state':'pending','pending':True,'complete':False,'retry_after':2,
        'coverage':'unknown','received':0,'total':None,'error':None}
    active=bool(row.lease_until and row.lease_until>now())
    pending=active or bool(row.next_attempt_at)
    delay=max(1,int((row.next_attempt_at-now()).total_seconds())+1) if row.next_attempt_at else 2
    state='loading' if active else 'retry' if row.error_code and pending else 'pending' if pending else 'ready'
    return {'state':state,'pending':pending,'complete':bool(row.complete) and not pending,
        'coverage':row.coverage or 'unknown','received':row.received or 0,'total':row.total,
        'error':row.error_code,'retry_after':min(3600,delay),
        **({'projection_only':True} if pending and getattr(row,'projection_only',False) else {})}


def usable_credit_status(row, view):
    if getattr(row, 'usable_principals', False):
        return {**view, 'state': 'ready', 'pending': False, 'error': None}
    return view


def _parse_naive_dt(value):
    if value is None or isinstance(value, datetime):
        return value
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed


def defer_or_status(
    header_dict: dict | None,
    *,
    kind: str,
    provider: str,
    work_id: int,
    entity_id: int | None = None,
    has_imdb_title: bool = True,
    has_shared_credit: bool = False,
    pending_admissions: list | None = None,
    reset_snapshot_kinds: tuple[str, ...] = (),
):
    """Compute job status from a prefetched snapshot header and queue any admission off-path."""
    from types import SimpleNamespace

    if kind == JOB and provider == 'imdb' and not has_imdb_title and not has_shared_credit:
        return unmapped_status()
    stamp = now()
    row = None
    if header_dict is not None:
        row = SimpleNamespace(
            coverage=header_dict.get('coverage'),
            complete=header_dict.get('complete'),
            received=header_dict.get('received'),
            total=header_dict.get('total'),
            requested_at=header_dict.get('requested_at'),
            access_revision=header_dict.get('access_revision'),
            usable_principals=bool(header_dict.get('usable_principals')),
            lease_until=_parse_naive_dt(header_dict.get('lease_until')),
            next_attempt_at=_parse_naive_dt(header_dict.get('next_attempt_at')),
            error_code=header_dict.get('error_code'),
            expires_at=_parse_naive_dt(header_dict.get('expires_at')),
        )
    view = status_view(row)
    target_entity = entity_id if entity_id is not None else work_id
    if kind == JOB and provider == 'imdb' and row and row.access_revision and not view['pending']:
        if row.access_revision == settings.imdb_title_credit_access_revision:
            return usable_credit_status(row, view)
        if pending_admissions is not None:
            pending_admissions.append((provider, kind, work_id, target_entity, reset_snapshot_kinds))
        return {**view, 'state': 'pending', 'pending': True, 'complete': False, 'error': None, 'retry_after': 2}
    mapped = kind == JOB and provider == 'imdb' and row is not None and row.coverage == 'mapped'
    needs_demand = mapped or not row or view['pending'] or not row.expires_at or row.expires_at <= stamp
    needs_unmapped_check = (kind == JOB and provider == 'imdb' and row is not None
                            and row.coverage == 'unmapped' and not view['pending'] and has_imdb_title)
    if needs_unmapped_check:
        if pending_admissions is not None:
            pending_admissions.append((provider, kind, work_id, target_entity, reset_snapshot_kinds))
        return {**view, 'state': 'pending', 'pending': True, 'complete': False, 'error': None, 'retry_after': 2}
    if row and (row.next_attempt_at or (row.lease_until and row.lease_until > stamp)
                or (not mapped and row.expires_at and row.expires_at > stamp)):
        if (needs_demand or reset_snapshot_kinds
                or (row.next_attempt_at and (not row.requested_at or row.requested_at < (stamp - timedelta(days=1)).isoformat()))):
            if pending_admissions is not None:
                pending_admissions.append((provider, kind, work_id, target_entity, reset_snapshot_kinds))
        return usable_credit_status(row, view)
    if pending_admissions is not None:
        pending_admissions.append((provider, kind, work_id, target_entity, reset_snapshot_kinds))
    return {**view, 'state': 'pending', 'pending': True, 'complete': False, 'error': None, 'retry_after': 2}


async def admit_batch(engine, jobs: list[tuple[str, str, int, int, tuple[str, ...]]]):
    """Run deferred enrichment admissions in one background transaction off the GET path."""
    if not jobs:
        return
    from core.game_source_cache import session_factory

    try:
        async with session_factory(engine).begin() as db:
            for provider, kind, work_id, entity_id, reset_kinds in jobs:
                if reset_kinds:
                    await db.execute(update(MetadataSnapshot).where(
                        MetadataSnapshot.provider == provider,
                        MetadataSnapshot.entity_id == entity_id,
                        MetadataSnapshot.kind.in_(reset_kinds),
                        MetadataSnapshot.lease_until.is_(None),
                        MetadataSnapshot.next_attempt_at.is_(None),
                    ).values(expires_at=None).execution_options(synchronize_session=False))
                await request(db, work_id, kind=kind, entity_id=entity_id, provider=provider)
    except Exception:
        log.warning('Deferred game enrichment admission failed', exc_info=True)


async def status(db,work_id,*,kind=JOB,provider='imdb'):
    row = await header(db,work_id,kind=kind,provider=provider)
    if kind == JOB and provider == 'imdb' and row and row.coverage == 'shared':
        from core.game_imdb_bindings import shared_editions
        shared = (await db.execute(shared_editions(work_id))).one_or_none()
        if shared:
            row = await header(db, shared.owner_id)
    if kind == JOB and provider == 'imdb' and not row and not await db.scalar(select(has_title(work_id))):
        return unmapped_status()
    return usable_credit_status(row, status_view(row))


class GameIMDbEnrichment:
    def __init__(self,sessions,*,bindings=None,page_budget=12,mapping_only=None,detail_only=None):
        self.sessions=sessions
        self.bindings=bindings or GameIMDbBindings(sessions)
        self.source=self.bindings.source
        self.page_budget=page_budget
        self.mapping_only=(os.environ.get('GAME_IMDB_MAPPING_ONLY')=='1') if mapping_only is None else bool(mapping_only)
        self.detail_only=(os.environ.get('GAME_IMDB_DETAIL_ONLY')=='1') if detail_only is None else bool(detail_only)

    async def page_size(self,work_id,state):
        # Origin priority is not enough: a click can promote an already-running
        # mapper job, and that foreground demand can expire between turns.
        from core.game_work import Priority,job_key
        from models.game_runner import GameWorkDemand
        if state.get('page_size_fallback'):return 100
        async with self.sessions() as db:
            demand=(await db.execute(select(GameWorkDemand.priority,GameWorkDemand.active_until).where(
                GameWorkDemand.key==job_key('imdb',JOB,work_id)))).one_or_none()
            foreground=bool(demand and demand.priority==Priority.DIRECT and demand.active_until>now())
            if not foreground:return 100
            if state.get('cursor') or state.get('staging'):return 250
            previous=(await db.execute(snapshot(COMPONENT,state['title_id']).with_only_columns(
                MetadataSnapshot.entity_id,MetadataSnapshot.payload['complete'].as_boolean()))).one_or_none()
            # A sizing hint only. Publication still rechecks staging under the
            # write lock so a concurrent complete projection stays protected.
            return 250 if previous and previous[0]==work_id and previous[1] else 100

    async def run(self,work_id):
        key=(id(self.sessions),work_id)
        task=_flights.get(key)
        if task is None:
            if len(_flights)>=64:return 'busy'
            task=asyncio.create_task(self._bounded(work_id))
            _flights[key]=task
            def done(finished):
                if _flights.get(key) is finished:_flights.pop(key,None)
                if not finished.cancelled():finished.exception()
            task.add_done_callback(done)
        return await asyncio.shield(task)

    async def _bounded(self,work_id):
        async with _slots:
            return await self._run(work_id)

    async def claim(self,work_id):
        async with self.sessions() as db:
            job=await db.scalar(snapshot(JOB,work_id).with_for_update())
            if not job or not job.next_attempt_at or job.next_attempt_at>now() or job.lease_until and job.lease_until>now():
                return None
            if pause_unused(job,now()):
                await db.commit();return None
            token=uuid.uuid4().hex
            job.lease_token=token
            job.lease_until=now()+timedelta(minutes=3)
            state=dict(job.payload or {})
            state['_mapping_request']=(job.coverage or {}).get('mapping_revalidation')
            await db.commit()
            return token,state

    async def _run(self,work_id):
        from core.game_work import job_context
        async with job_context(self.sessions, 'imdb', JOB, work_id):
            return await self._execute(work_id)

    async def _execute(self,work_id):
        claimed=await self.claim(work_id)
        if not claimed:return 'cached'
        token,state=claimed
        expected_request=state.get('_mapping_request')
        try:
            from core.game_work import work_context, Priority
            from core.game_work import current
            reserved=current.get().priority==Priority.AUTOMATIC and (expected_request or state.get('imdb_candidate'))
            with work_context(scope='imdb-renewal' if reserved else None):
                binding=await self.bindings.resolve(work_id, imdb_first=True, candidate=state.get('imdb_candidate'))
            if binding['status']!='bound':
                await self.finish_unmatched(work_id,token,binding['status'],expected_request=expected_request,
                    checked_no_connection=binding.get('checked_no_connection', False), local_miss=binding.get('local_miss'))
                return binding['status']
            if self.mapping_only or state.get('imdb_candidate') or reserved:
                await self.finish_mapping_only(work_id, token, binding)
                return 'mapped'
            title_id=binding['binding']['id']
            binding_revision=(binding['binding'].get('evidence') or {}).get('evidence_revision')
            started=state.get('started_at')
            recent=False
            if isinstance(started,str):
                try:recent=now()-datetime.fromisoformat(started)<timedelta(days=1)
                except ValueError:pass
            if not recent or state.get('title_id')!=title_id or 'cursor' not in state or state.get('binding_revision')!=binding_revision:
                state={'state':'partial','title_id':title_id,'generation':uuid.uuid4().hex,
                    'started_at':now().isoformat(),'cursor':None,'seen_cursors':[],
                    'received':0,'total':None,'pages':0,'occurrences':{},'omitted':0,'complete':False}
            state.update(binding_revision=binding_revision,_mapping_request=expected_request)
            try:
                await self.publish_principals(work_id, token, title_id, binding_revision)
            except catalogue.IdentityConflict:
                log.warning('IMDb dataset credits could not be attached to game %s', work_id)
            access_key = f'web-title-credits:v{settings.imdb_title_credit_access_revision}'
            async with self.sessions() as db:
                entitlement_denial = await db.scalar(snapshot(ACCESS, access_key).with_only_columns(
                    MetadataSnapshot.error_code))
            if entitlement_denial:
                await self.fail(work_id, token, entitlement_denial, access_denied=True)
                return 'retry'
            deadline=monotonic()+55
            for _ in range(self.page_budget):
                async with asyncio.timeout(max(1,deadline-monotonic())):
                    size=await self.page_size(work_id,state)
                    try:
                        page=await self.source.credits(title_id,state['cursor'],**({'page_size':size} if size!=100 else {}))
                    except ProviderError as error:
                        if error.code not in ('forbidden', 'not_entitled'):
                            raise
                        if error.code in ('forbidden', 'not_entitled'):
                            async with self.sessions.begin() as db:
                                await db.execute(insert(MetadataSnapshot).values(provider='imdb', kind=ACCESS,
                                    external_id=access_key, error_code=error.code, fetched_at=now())
                                    .on_conflict_do_nothing(constraint='uq_catalogue_snapshot'))
                        await self.fail(work_id, token, error.code, access_denied=True, retry_after=error.retry_after)
                        return 'retry'
                    if page.get('page_size_fallback'):state['page_size_fallback']=True
                if state['total'] is not None and page['total']!=state['total']:
                    # A changing connection cannot be certified from mixed pages.
                    await self.fail(work_id,token,'changed_connection',restart=True)
                    return 'partial'
                if page['has_next'] and page['cursor'] in state['seen_cursors']:
                    raise ProviderError('bad_response')
                received=state['received']+len(page['rows'])
                if received>page['total'] or not page['has_next'] and received!=page['total']:
                    raise ProviderError('bad_response')
                if not await self.publish(work_id,token,state,page):return 'superseded'
                if not page['has_next']:return 'ready' if state['complete'] else 'partial'
                if monotonic()>=deadline:break
            await self.continue_later(work_id,token,state)
            return 'partial'
        except (ProviderError,catalogue.IdentityConflict,TimeoutError) as error:
            code=error.code if isinstance(error,ProviderError) else 'identity_conflict' if isinstance(error,catalogue.IdentityConflict) else 'timeout'
            await self.fail(work_id,token,code,retry_after=getattr(error,'retry_after',None))
            return 'retry'
        except asyncio.CancelledError:
            await self.release(work_id,token)
            raise
        except Exception:
            await self.fail(work_id,token,'ingestion_failed')
            return 'retry'

    async def finish_mapping_only(self, work_id, token, binding):
        """Close identity work while leaving detail admission to its own lane."""
        async with self.sessions() as db:
            job = await db.scalar(snapshot(JOB, work_id).with_for_update())
            if not job or job.lease_token != token:
                return
            job.payload = {'state': 'mapped', 'complete': True,
                           'title_id': binding['binding']['id']}
            job.coverage = {**(job.coverage or {}), 'state': 'mapped',
                            'mapping_complete': True, 'detail_pending': True}
            job.lease_token = job.lease_until = job.next_attempt_at = None
            job.error_code = None
            job.expires_at = now() + timedelta(days=30)
            job.fetched_at = now()
            await db.commit()

    async def publish_principals(self, work_id, token, title_id, binding_revision, *, reference=None, release_lease=False):
        if reference is None:
            reference = await title_reference(self.sessions, title_id, include_principals=True)
        if not reference or not reference['coverage'].get('principal_credits'):
            return
        async with self.sessions() as db:
            await catalogue.write_lock(db)
            job = await db.scalar(snapshot(JOB, work_id).with_for_update())
            if not job or job.lease_token != token:
                return
            changed = await self.apply_principals(db, job, title_id, binding_revision, reference)
            if release_lease:
                job.lease_token = job.lease_until = None
            if changed or release_lease:
                await db.commit()
            if changed:
                from core.game_credit_updates import published
                published(db.bind, work_id)

    async def apply_principals(self, db, job, title_id, binding_revision, reference):
        # The catalogue lock serializes publication with generation swaps and remaps.
        from core.game_imdb_snapshot import fresh_principal_generation, principal_fingerprint
        if await db.scalar(fresh_principal_generation()) != reference['generation']:
            return None
        work_id = job.entity_id
        _, native, binding, _ = await context(db, work_id, participation=True)
        if not binding or binding.external_id != title_id or (
                binding.evidence or {}).get('evidence_revision') != binding_revision or (
                binding.evidence or {}).get('mapping_state', 'active') != 'active':
            return None
        fingerprint = principal_fingerprint(reference['value'])
        coverage = job.coverage or {}
        if (coverage.get('principal_title') == title_id
                and coverage.get('principal_fingerprint') == fingerprint):
            return False
        rows = reference['value'].get('principals', [])
        doc, _ = credit_document(native, title_id, rows, generation=reference['generation'])
        if doc['credits']:
            from core.game_imdb_people import bridge_people
            await bridge_people(db, doc['credits'])
            await catalogue.ingest_document(db, doc, DATASET, project_screen_roles=False)
        await db.execute(update(CatalogueCredit).where(
            CatalogueCredit.work_id == work_id, CatalogueCredit.provider == DATASET,
            CatalogueCredit.source_key.not_in([credit['source_key'] for credit in doc['credits']]),
            CatalogueCredit.attributes['source_active'].as_boolean().is_distinct_from(False))
            .values(attributes=CatalogueCredit.attributes.op('||')({'source_active': False}))
            .execution_options(synchronize_session=False))
        job.coverage = {**(job.coverage or {}), 'principal_generation': reference['generation'],
                        'principal_fingerprint': fingerprint, 'principal_title': title_id}
        return True

    async def publish(self,work_id,token,state,page):
        async with self.sessions() as db:
            await catalogue.write_lock(db)
            job=await db.scalar(snapshot(JOB,work_id).with_for_update())
            if not job or job.lease_token!=token:return False
            work,native,binding,_=await context(db,work_id,participation=True)
            from core.game_title_match import SUPPORTED_VERSIONS
            evidence=(binding.evidence or {}) if binding else {}
            if ((job.coverage or {}).get('mapping_revalidation')!=state.get('_mapping_request')
                or evidence.get('evidence_revision')!=state.get('binding_revision')
                or evidence.get('mapping_state','active')!='active'
                or binding and binding.source=='matched' and evidence.get('matcher_version') not in SUPPORTED_VERSIONS):
                job.lease_token=job.lease_until=None
                job.error_code='mapping_changed'
                job.next_attempt_at=now();job.expires_at=None
                await db.commit()
                return False
            if not binding or binding.external_id!=state['title_id']:
                job.lease_token=job.lease_until=None
                job.error_code='identity_conflict'
                job.next_attempt_at=None
                await db.commit()
                return False
            doc,occurrences=await asyncio.to_thread(credit_document,native,state['title_id'],page['rows'],
                generation=state['generation'],offset=state['received'],occurrences=state['occurrences'],
                page_number=state['pages'])
            # Imported below to keep provider transport independent of identity
            # reconciliation and to avoid any per-credit provider requests.
            from core.game_imdb_people import bridge_people
            if 'staging' not in state:
                previous=await db.scalar(snapshot(COMPONENT,state['title_id']))
                state['staging']=bool(previous and previous.entity_id==work_id and (previous.payload or {}).get('complete'))
            if not state['staging']:
                await bridge_people(db,doc['credits'])
                await catalogue.ingest_document(db,doc,'imdb',project_screen_roles=False)
            raw_key=f"{state['title_id']}:{state['generation']}:{state['pages']}"
            await db.execute(insert(MetadataSnapshot).values(provider='imdb',kind=PAGE,external_id=raw_key,
                entity_id=work_id,payload=page,coverage={'page':state['pages']},fetched_at=now()).on_conflict_do_nothing())
            state.update(header=page['header'],cursor=page['cursor'] if page['has_next'] else None,
                received=state['received']+len(page['rows']),total=page['total'],pages=state['pages']+1,
                occurrences=occurrences,omitted=state['omitted']+doc['coverage']['omitted_rows'])
            if page['has_next']:state['seen_cursors']=[*state['seen_cursors'],page['cursor']]
            if page['has_next']:job.lease_until=now()+timedelta(minutes=3)
            if (job.coverage or {}).get('release_watch'):state['release_watch']=True
            state['complete']=not page['has_next'] and state['omitted']==0
            if not page['has_next']:
                if state['complete']:
                    if state['staging']:
                        # Retain the previous complete projection until every
                        # new page is valid. A partial refresh never mixes into
                        # or empties an already usable cast/crew collection.
                        pages=list(await db.scalars(select(MetadataSnapshot.payload).where(
                            MetadataSnapshot.provider=='imdb',MetadataSnapshot.kind==PAGE,
                            MetadataSnapshot.entity_id==work_id,MetadataSnapshot.external_id.like(
                                f"{state['title_id']}:{state['generation']}:%"))
                            .order_by(cast(MetadataSnapshot.coverage['page'].astext,Integer))))
                        doc,_=await asyncio.to_thread(credit_document,native,state['title_id'],
                            [row for stored in pages for row in stored['rows']],generation=state['generation'])
                        await bridge_people(db,doc['credits'])
                        await catalogue.ingest_document(db,doc,'imdb',project_screen_roles=False)
                    await db.execute(update(CatalogueCredit).where(CatalogueCredit.work_id==work_id,
                        CatalogueCredit.provider=='imdb',func.coalesce(
                            CatalogueCredit.attributes['imdb_generation'].astext,'')!=state['generation'],
                        CatalogueCredit.scope!='person',
                        ~select(CharacterPerformance.id).where(CharacterPerformance.credit_id==CatalogueCredit.id,
                            CharacterPerformance.source=='reviewed').exists())
                        .values(attributes=CatalogueCredit.attributes.op('||')({'source_active':False}))
                        .execution_options(synchronize_session=False))
                    await db.execute(insert(MetadataSnapshot).values(provider='imdb',kind=COMPONENT,
                        external_id=state['title_id']).on_conflict_do_nothing())
                    component=await db.scalar(snapshot(COMPONENT,state['title_id']).with_for_update())
                    component.entity_id=work_id
                    component.payload={key:state[key] for key in ('title_id','generation','header','received','total','pages','complete')}
                    component.coverage={'source_complete':True,'projection_complete':True,'source':'imdb',
                        'scope':'retrieved_connection','credits_complete':False}
                    component.fetched_at=now()
                    component.expires_at=now()+timedelta(days=30)
                    await db.execute(delete(MetadataSnapshot).where(MetadataSnapshot.provider=='imdb',
                        MetadataSnapshot.kind==PAGE,MetadataSnapshot.entity_id==work_id,
                        ~MetadataSnapshot.external_id.like(f"{state['title_id']}:{state['generation']}:%")))
                state['state']='complete' if state['complete'] else 'partial'
                # Closed connections have no continuation cursor. Their complete
                # source pages remain cached; omitted identities stay partial.
                state.pop('cursor',None)
                state.pop('occurrences',None)
                state.pop('seen_cursors',None)
                job.lease_token=job.lease_until=None
                job.next_attempt_at=None
                release=(work.attributes or {}).get('release_date') or ''
                established=bool(release and release[:4].isdigit() and int(release[:4])<now().year)
                release_watch=bool(state.get('release_watch'))
                days=(30 if established and not release_watch else 7) if state['complete'] else 1
                from core.game_background import release_week
                if state['complete'] and await release_week(db,native,now()):
                    days=1
                    release_watch=True
                if release_watch:state['release_watch']=True
                job.expires_at=now()+timedelta(days=days)
            job.payload=dict(state)
            job.coverage=retain_demand(job,{**{key:state.get(key) for key in ('state','complete','received','total')},
                'mapping_revalidation':state.get('_mapping_request'),
                **principal_coverage(job),
                **({'release_watch':True} if state.get('release_watch') else {})})
            job.fetched_at=now()
            job.error_code=None
            job.attempts=0
            if state['complete']:
                work.game_refresh_observations = {**(work.game_refresh_observations or {}), CREDIT_OBSERVATION: {
                    'imdb_id': state['title_id'], 'igdb_id': native, 'binding_revision': state.get('binding_revision'),
                    'access_revision': settings.imdb_title_credit_access_revision,
                    'expires_at': job.expires_at.replace(tzinfo=timezone.utc).timestamp(),
                    'received': state['received'], 'total': state['total'],
                }}
            await db.commit()
            from core.game_credit_updates import published
            published(db.bind,work_id)
            return True

    async def continue_later(self,work_id,token,state):
        async with self.sessions() as db:
            job=await db.scalar(snapshot(JOB,work_id).with_for_update())
            if job and job.lease_token==token:
                if (job.coverage or {}).get('mapping_revalidation')!=state.get('_mapping_request'):
                    job.lease_token=job.lease_until=None;job.next_attempt_at=now();job.expires_at=None
                    await db.commit();return
                job.payload=dict(state)
                job.coverage=retain_demand(job,{**{key:state.get(key) for key in ('state','complete','received','total')},
                    'mapping_revalidation':state.get('_mapping_request'),
                    **principal_coverage(job)})
                job.lease_token=job.lease_until=None
                job.next_attempt_at=now()
                await db.commit()

    async def finish_unmatched(self,work_id,token,state,*,expected_request=None,checked_no_connection=False,local_miss=None):
        async with self.sessions() as db:
            if local_miss:
                # Dataset publication and settled misses must observe each other.
                await catalogue.write_lock(db)
            job=await db.scalar(snapshot(JOB,work_id).with_for_update())
            if job and job.lease_token==token:
                marker=(job.coverage or {}).get('mapping_revalidation')
                if marker!=expected_request:
                    job.lease_token=job.lease_until=None
                    job.next_attempt_at=now()
                    job.expires_at=None
                    await db.commit();return
                job.payload={'state':state,'complete':False, **({'local_miss':local_miss} if local_miss else {})}
                reviews={k:v for k,v in (job.coverage or {}).items() if k.startswith('reviewed')}
                job.coverage=retain_demand(job,{**reviews,'state':state,'complete':False,'retry_mode':'on_demand',
                    **({'checked_no_connection': True} if checked_no_connection else {}),
                    **({'lookup_names':local_miss['names'], 'dataset_generation':local_miss['dataset_generation']}
                       if local_miss else {})})
                job.lease_token=job.lease_until=job.next_attempt_at=None
                stamp = now()
                release = await release_context(db,work_id)
                job.expires_at=content_recheck(release,stamp)
                if getattr(release, 'created_at', None) and release.created_at + timedelta(days=30) > stamp:
                    job.expires_at = min(job.expires_at, stamp + timedelta(days=1 if not job.fetched_at else 7))
                if local_miss:
                    from models.game_mapping import GameMappingGeneration
                    generation = await db.scalar(select(GameMappingGeneration.id).where(
                        GameMappingGeneration.source == 'imdb', GameMappingGeneration.active.is_(True)))
                    if generation != local_miss['dataset_generation']:
                        job.expires_at = stamp
                    elif checked_no_connection and state == 'unmapped':
                        try:
                            work, native, binding, _ = await context(db, work_id)
                        except catalogue.IdentityConflict:
                            work = None
                        if work and binding is None and work.updated_at.isoformat() == local_miss['local_revision']:
                            observed = {'igdb_id': native, 'dataset_generation': generation,
                                        'local_revision': local_miss['local_revision'],
                                        'access_revision': settings.imdb_title_credit_access_revision,
                                        'expires_at': job.expires_at.replace(tzinfo=timezone.utc).timestamp()}
                            work.game_refresh_observations = {**(work.game_refresh_observations or {}), CREDIT_OBSERVATION: observed}
                job.fetched_at = stamp
                job.error_code=None;job.attempts=0
                await db.commit()

    async def fail(self,work_id,token,code,*,restart=False,retry_after=None,access_denied=False):
        async with self.sessions() as db:
            job=await db.scalar(snapshot(JOB,work_id).with_for_update())
            if job and job.lease_token==token:
                if restart:
                    job.payload={'state':'partial','complete':False}
                    job.coverage={**(job.coverage or {}),'state':'partial','complete':False}
                job.lease_token=job.lease_until=None
                release=await release_context(db,work_id) if code in CONTENT_FAILURES else None
                stamp = now()
                schedule_failure(job,code,stamp,work=release,retry_after=retry_after)
                if (access_denied or (code in FALLBACK_ERRORS and job.attempts >= DATASET_RETRY_LIMIT
                        and job.coverage.get('principal_generation') and await db.scalar(select(active_principals(work_id))))):
                    job.next_attempt_at = None
                    job.coverage = {**job.coverage, 'retry_mode': 'on_demand', 'pending': False}
                    if access_denied:
                        job.coverage['access_revision'] = settings.imdb_title_credit_access_revision
                        job.expires_at = None
                    else:
                        recheck = content_recheck(await release_context(db,work_id), stamp)
                        job.expires_at = max(min(recheck, stamp + DATASET_RECHECK_LIMIT),
                            stamp + timedelta(seconds=retry_after or 0))
                await db.commit()

    async def release(self,work_id,token):
        async with self.sessions() as db:
            await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='imdb',
                MetadataSnapshot.kind==JOB,MetadataSnapshot.external_id==str(work_id),MetadataSnapshot.lease_token==token)
                .values(lease_token=None,lease_until=None,next_attempt_at=now()).execution_options(synchronize_session=False))
            await db.commit()

    async def tick(self):
        from core.game_work import active_search_targets, eligible_jobs, job_order
        from models.catalogue import CatalogueIdentity
        lane_filters = []
        if self.mapping_only:
            lane_filters.append(func.coalesce(MetadataSnapshot.coverage['state'].astext, '') != 'mapped')
            lane_filters.append(or_(
                MetadataSnapshot.coverage['mapping_revalidation'].astext.is_not(None),
                ~select(CatalogueIdentity.id).where(
                    CatalogueIdentity.entity_id == MetadataSnapshot.entity_id,
                    CatalogueIdentity.namespace == 'imdb.title',
                ).exists(),
            ))
        elif self.detail_only:
            lane_filters.append(or_(
                MetadataSnapshot.coverage['state'].astext == 'mapped',
                select(CatalogueIdentity.id).where(
                    CatalogueIdentity.entity_id == MetadataSnapshot.entity_id,
                    CatalogueIdentity.namespace == 'imdb.title',
                ).exists(),
            ))
        async with self.sessions() as db:
            demanded = await active_search_targets(db, f'job:imdb:{JOB}:')
            due=select(MetadataSnapshot.entity_id).where(MetadataSnapshot.provider=='imdb',
                MetadataSnapshot.kind==JOB,MetadataSnapshot.next_attempt_at<=now(),
                *lane_filters,
                or_(MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.lease_until<=now()))
            ids=list(await db.scalars(due.where(eligible_jobs())
                .order_by(job_order(demanded),MetadataSnapshot.next_attempt_at,MetadataSnapshot.id).limit(
                    max(1, int(os.environ.get('GAME_IMDB_TICK_LIMIT', '2'))))))
            if not ids and not self.detail_only:
                # The broad IGDB feeder may be disabled or have no viewer interest.
                # Take one reserved IMDb proposal or retained-ID recheck at idle.
                ids=list(await db.scalars(due.where(or_(
                    MetadataSnapshot.payload['imdb_candidate']['id'].astext.is_not(None),
                    MetadataSnapshot.coverage['mapping_revalidation'].astext.is_not(None)
                        & has_title(MetadataSnapshot.entity_id)))
                    .order_by(MetadataSnapshot.next_attempt_at,MetadataSnapshot.id).limit(1)))
        if ids:
            try:results = await asyncio.gather(*(self.run(work_id) for work_id in ids))
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():raise
                return False  # Automatic provider admission yielded to a viewer.
            return any(result not in ('busy', 'cached', 'superseded', 'retry') for result in results)
        return False


async def scheduler():
    from db import AsyncSessionLocal
    from core.worker_signals import TopicWaiter, event_for, snapshot_topic
    service=GameIMDbEnrichment(AsyncSessionLocal,page_budget=1)
    topic=snapshot_topic('imdb', JOB)
    loop=asyncio.get_running_loop();wake=event_for(topic);_wakeups[loop]=wake
    waiter=TopicWaiter(topic)
    try:
        while True:
            waiter.clear()
            delay=30
            try:
                if await service.tick():delay=0
            except asyncio.CancelledError:raise
            except Exception:
                log.warning('Game credit queue is temporarily unavailable')
                delay=30
            if delay:
                await waiter.wait(delay)
    finally:
        if _wakeups.get(loop) is wake:_wakeups.pop(loop,None)
        tasks=[task for (scope,_),task in list(_flights.items()) if scope==id(AsyncSessionLocal)]
        for task in tasks:task.cancel()
        if tasks:await asyncio.gather(*tasks,return_exceptions=True)
