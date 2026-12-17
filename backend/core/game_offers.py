"""Country-scoped Steam offers backed by the existing shared ITAD price cache."""
import asyncio
import logging
import re
from datetime import datetime,timedelta,timezone
from typing import NamedTuple
from urllib.parse import urlsplit

from sqlalchemy import or_,select,update
from sqlalchemy.dialects.postgresql import insert

from core import catalogue
from core.config import settings
from core.enrichment_retry import requested_coverage
from core.catalogue_providers import ProviderError
from core.countries import country_code
from core.game_edition_sources import steam_store
from core.game_types import capabilities
from core.itad_prices import offer_expiry
from models import UserProfileData
from models.catalogue import CatalogueEntity,MetadataSnapshot,SteamPriceSnapshot

log=logging.getLogger(__name__)
_wake=asyncio.Event()
UNLOADED_COUNTRY = object()
QUOTE_COLUMNS = (SteamPriceSnapshot.steam_app_id, SteamPriceSnapshot.country, SteamPriceSnapshot.current,
                 SteamPriceSnapshot.historical_low, SteamPriceSnapshot.historical_low_at, SteamPriceSnapshot.url,
                 SteamPriceSnapshot.fetched_at, SteamPriceSnapshot.refresh_after)


class OverviewQuote(NamedTuple):
    app: str
    region: str
    row: dict | None


def notify_refresh(result):
    """Wake only after the caller committed admission; the durable queue owns work."""
    state=result.get('status') or {}
    if state.get('pending') and state.get('state')=='pending' and not state.get('error'):
        from core import worker_signals
        _wake.set()
        worker_signals.wake(worker_signals.snapshot_topic('itad', 'price'))


def now():return datetime.now(timezone.utc).replace(tzinfo=None)


async def price_header(db,key):
    return (await db.execute(select(MetadataSnapshot.entity_id,MetadataSnapshot.expires_at,MetadataSnapshot.fetched_at,
        MetadataSnapshot.next_attempt_at,MetadataSnapshot.lease_until,MetadataSnapshot.error_code,
        MetadataSnapshot.coverage['requested_at'].astext.label('requested_at')).where(
        MetadataSnapshot.provider=='itad',MetadataSnapshot.kind=='price',MetadataSnapshot.external_id==key))).one_or_none()


def status_view(row):
    if not row:return {'state':'unavailable','pending':False,'retry_after':0}
    active=bool(row.lease_until and row.lease_until>now());pending=active or bool(row.next_attempt_at)
    delay=max(1,int((row.next_attempt_at-now()).total_seconds())+1) if row.next_attempt_at else 1
    return {'state':'loading' if active else 'retry' if row.error_code and pending else 'pending' if pending else 'ready',
        'pending':pending,'retry_after':min(3600,delay),'error':row.error_code,'complete':bool(row.fetched_at) and not pending}


async def admit(db,key,work_id):
    row=await price_header(db,key);stamp=now()
    active=bool(row and row.lease_until and row.lease_until>stamp)
    if row and (active or row.entity_id==work_id and (row.next_attempt_at or row.expires_at and row.expires_at>stamp)):
        if row.entity_id==work_id and row.next_attempt_at and (not row.requested_at or row.requested_at<(stamp-timedelta(days=1)).isoformat()):
            await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='itad',MetadataSnapshot.kind=='price',
                MetadataSnapshot.external_id==key).values(coverage=MetadataSnapshot.coverage.op('||')(requested_coverage(stamp))))
        return status_view(row)
    statement=insert(MetadataSnapshot).values(provider='itad',kind='price',external_id=key,entity_id=work_id,next_attempt_at=stamp,coverage=requested_coverage(stamp))
    await db.execute(statement.on_conflict_do_update(constraint='uq_catalogue_snapshot',
        set_={'next_attempt_at':stamp,'entity_id':work_id,'coverage':MetadataSnapshot.coverage.op('||')(requested_coverage(stamp))},where=(
            or_(MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.lease_until<=stamp)
            & or_(MetadataSnapshot.entity_id.is_distinct_from(work_id),
                MetadataSnapshot.next_attempt_at.is_(None)&or_(MetadataSnapshot.expires_at.is_(None),MetadataSnapshot.expires_at<=stamp)))))
    from core import worker_signals
    await worker_signals.notify(db, worker_signals.snapshot_topic('itad', 'price'))
    return {'state':'pending','pending':True,'retry_after':1,'error':None,'complete':False}


def loaded_country(viewer):
    """Reuse the profile already read during session authentication."""
    if viewer is None:
        return None
    if 'profile' in vars(viewer):
        return viewer.profile.country if viewer.profile else None
    return UNLOADED_COUNTRY


async def country(db,user_id,hint=None,*,saved=UNLOADED_COUNTRY):
    if saved is UNLOADED_COUNTRY:
        saved = await db.scalar(select(UserProfileData.country).where(UserProfileData.user_id==user_id)) if user_id else None
    return effective_country(saved, hint)


def effective_country(saved, hint):
    account=country_code(saved) if isinstance(saved,str) else None
    detected=country_code(hint) if isinstance(hint,str) else None
    if hint is not None and not detected:raise ProviderError('invalid_request')
    return {'country':account or detected or 'US','source':'account' if account else 'device' if detected else 'fallback'}


def overview_region(viewer, hint):
    saved = loaded_country(viewer)
    if saved is UNLOADED_COUNTRY or hint is not None and not country_code(hint):
        return None  # The normal authorized offer reader owns lookup and validation.
    return effective_country(saved, hint)['country']


def public_link(value):
    if not isinstance(value,str):return None
    try:
        parsed=urlsplit(value)
        return value if parsed.scheme=='https' and parsed.hostname and not parsed.username and not parsed.password else None
    except ValueError:return None


def selected_quote(work_id, app, region):
    # Reuse the unique work/app/country key and omit the raw provider payload.
    return select(*QUOTE_COLUMNS).where(
        SteamPriceSnapshot.work_id == work_id, SteamPriceSnapshot.steam_app_id == app, SteamPriceSnapshot.country == region)


def empty_view(effective, app=None):
    return {'country':effective['country'],'country_source':effective['source'],'steam_app_id':app,'offers':[],
            'status':{'state':'unavailable','pending':False,'retry_after':0}}


async def view(db,work,user_id,*,hint=None,identities=None,enqueue=False,store=None,viewer=None,quote=None,published_only=False):
    effective=await country(db,user_id,hint,saved=loaded_country(viewer) if viewer is not None else UNLOADED_COUNTRY)
    owner,app=store if store is not None else await steam_store(db,work,identities)
    base=empty_view(effective, app)
    if not app:return base
    if quote is not None and owner.id == work.id and quote.app == app and quote.region == effective['country']:
        row = quote.row
    else:
        row = (await db.execute(selected_quote(owner.id, app, effective['country']))).mappings().one_or_none()
    stamp = now()
    deadline = None
    if row:
        display = dict(row)
        deadline = display.pop('refresh_after')
        price = display['current']
        expiry = offer_expiry(price.get('expires_at')) if isinstance(price, dict) else None
        if expiry and expiry.replace(tzinfo=None) <= stamp:
            price = None
        base['offers'].append({**display, 'current': price, 'url': public_link(display['url'])})
    key=f'{app}:{effective["country"]}'
    if published_only or not settings.itad_api_key:
        state={'state':'ready' if base['offers'] else 'unavailable','pending':False,'retry_after':0}
    elif deadline and deadline > stamp:
        state = {'state': 'ready', 'pending': False, 'retry_after': 1, 'error': None, 'complete': True}
    elif enqueue and effective['source']!='fallback':
        state=await admit(db,key,owner.id)
    else:
        state=status_view(await price_header(db,key))
    base['status']=state
    return base


async def run_due(factory,*,client=None,limit=2):
    from core.catalogue_providers import CatalogueProviders,ProviderHTTP
    if client is None:
        if not settings.itad_api_key:return 0
        client=CatalogueProviders(ProviderHTTP(session_factory=factory))
    stamp=now()
    async with factory() as db:
        jobs=(await db.execute(select(MetadataSnapshot.external_id,MetadataSnapshot.entity_id).where(
            MetadataSnapshot.provider=='itad',MetadataSnapshot.kind=='price',MetadataSnapshot.next_attempt_at<=stamp,
            or_(MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.lease_until<=stamp))
            .order_by(MetadataSnapshot.next_attempt_at,MetadataSnapshot.id).limit(limit))).all()
    async def refresh(key,work_id):
        match=re.fullmatch(r'([1-9][0-9]{0,18}):([A-Z]{2})',key)
        async with factory() as db:
            work=await db.get(CatalogueEntity,work_id) if work_id else None
            if not match or not country_code(match[2]) or not work or work.kind!='game' or not capabilities(work.attributes).searchable:
                await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='itad',
                    MetadataSnapshot.kind=='price',MetadataSnapshot.external_id==key).values(next_attempt_at=None,error_code='identity_conflict'))
                await db.commit();return 0
            # refresh_prices owns the existing durable app/country lease and
            # provider budget, also shared with explicit refresh requests.
            try:
                result=await catalogue.refresh_prices(db,client,work_id,match[1],match[2])
                return int(result['status']=='updated')
            except catalogue.IdentityConflict:
                await db.rollback()
                # Identity changed: retire admission, never invent a new app.
                await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='itad',
                    MetadataSnapshot.kind=='price',MetadataSnapshot.external_id==key).values(
                        next_attempt_at=None,error_code='identity_conflict'))
                await db.commit()
                return 0
    # One worker owns at most `limit` independent app/country leases. A slow
    # regional price must not hold up the other admitted price in the batch.
    async with asyncio.TaskGroup() as group:
        tasks=[group.create_task(refresh(key,work_id)) for key,work_id in jobs]
    return sum(task.result() for task in tasks)


async def scheduler():
    from db import AsyncSessionLocal
    from core.worker_signals import TopicWaiter, snapshot_topic
    waiter=TopicWaiter(snapshot_topic('itad', 'price'))
    while True:
        waiter.clear()
        _wake.clear()
        completed=0
        try:completed=await run_due(AsyncSessionLocal)
        except asyncio.CancelledError:raise
        except Exception:log.warning('Steam offer refresh is temporarily unavailable')
        if completed>=2 or _wake.is_set():continue
        await waiter.wait(30)
