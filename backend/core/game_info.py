"""Shared on-demand PC requirements and explicitly identified age-rating boards."""
from datetime import timedelta, timezone

from sqlalchemy import or_,update

from core import catalogue
from core.game_edition_sources import edition_sources_unknown, steam_store
from core.game_ratings import GameRatings,run_scheduler
from core.game_store_source import GameStoreSource
from core.game_imdb_enrichment import now,request as admit,status as job_status
from core.game_types import capabilities
from models.catalogue import MetadataSnapshot

JOB='game_info_job'
ATTRIBUTE = 'game_info'
READY = {'state': 'ready', 'pending': False, 'complete': True, 'coverage': 'complete',
         'received': 0, 'total': None, 'error': None, 'retry_after': 2}


def projection(work,app,identities,*,owner=None):
    stored=((owner or work).attributes or {}).get(ATTRIBUTE)
    data=dict(stored) if app and isinstance(stored,dict) and stored.get('steam_app_id')==app else {}
    # Explicit IGDB work identity and field provenance are required, never a
    # name match. IGDB remains primary; Steam fills missing named boards.
    if (work.field_sources or {}).get('attributes.age_ratings')=='igdb' and any(row.namespace=='igdb.game' for row in identities):
        rows=[row for row in (work.attributes or {}).get('age_ratings') or [] if isinstance(row,dict) and row.get('source')=='igdb']
        existing=data.get('age_ratings') or [];boards={row.get('board') for row in rows}
        data['age_ratings']=[*rows,*(row for row in existing if row.get('board') not in boards)]
    return {**data,'steam_app_id':app} if data else None


def summarize_requirements(data):
    if data is None or 'requirements' not in data:
        return
    requirements = data.pop('requirements')
    data['requirements_available'] = bool(isinstance(requirements, dict)
        and requirements.get('platform') == 'PC' and requirements.get('source') == 'steam'
        and any(isinstance(row, dict) and isinstance(row.get('value'), str) and row['value'].strip()
                and (not row.get('label') or isinstance(row['label'], str))
                for part in ('minimum', 'recommended') for row in requirements.get(part) or ()))


async def view(db,work,*,enqueue=False,identities=None,store=None,include_requirements=True,
               prefetched_jobs=None,pending_admissions=None):
    if not capabilities(work.attributes).searchable:return {'info':None,'status':{'state':'unavailable','pending':False,'complete':False}}
    if identities is None:
        from sqlalchemy import select
        from models.catalogue import CatalogueIdentity
        identities=list(await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id==work.id)))
    owner,app=store if store is not None else await steam_store(db,work,identities)
    data=projection(work,app,identities,owner=owner)
    if not app:
        ready=bool(data) and not edition_sources_unknown(work)
        return {'info':data,'status':{'state':'ready' if ready else 'unavailable','pending':False,'complete':ready}}
    from core.game_release_dates import steam_release_projection
    release = steam_release_projection(work)
    previous=(owner.attributes or {}).get(ATTRIBUTE) or {}
    observed = (owner.game_refresh_observations or {}).get(ATTRIBUTE)
    stored = isinstance(previous, dict) and previous.get('steam_app_id') == app
    fresh = False
    if (observed and stored
            and observed['steam_app_id'] == app and observed['content_fetched_at'] == previous.get('fetched_at')
            and (owner.field_sources or {}).get(f'attributes.{ATTRIBUTE}') == 'steam'):
        data['fetched_at'] = observed['fetched_at']
        fresh = observed['expires_at'] > now().replace(tzinfo=timezone.utc).timestamp()
    if not include_requirements and data is not None:
        summarize_requirements(data)
        if stored and 'requirements' in previous:
            if data['requirements_available'] or fresh:
                return {'info': data, 'release': release, 'status': READY.copy()}
            # A checked-empty title has no tab to open when a later Steam
            # update adds requirements. Keep its existing due discovery path.
    if fresh:
        return {'info': data, 'release': release, 'status': READY.copy()}
    if prefetched_jobs is not None and owner.id == work.id and enqueue:
        from core.game_imdb_enrichment import defer_or_status
        reset_kinds = (JOB,) if isinstance(previous, dict) and previous.get('steam_app_id') and previous['steam_app_id'] != app else ()
        state = defer_or_status(
            prefetched_jobs.get(f'steam:{JOB}'),
            kind=JOB, provider='steam', work_id=owner.id, entity_id=owner.id,
            pending_admissions=pending_admissions, reset_snapshot_kinds=reset_kinds,
        )
        return {'info': data, 'status': state, 'release': release}
    if enqueue and isinstance(previous,dict) and previous.get('steam_app_id') and previous['steam_app_id']!=app:
        await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='steam',MetadataSnapshot.kind==JOB,
            MetadataSnapshot.external_id==str(owner.id),MetadataSnapshot.coverage['steam_app_id'].astext.is_distinct_from(app),
            MetadataSnapshot.next_attempt_at.is_(None),or_(MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.lease_until<=now()))
            .values(expires_at=None).execution_options(synchronize_session=False))
    state=await (admit(db,owner.id,kind=JOB,provider='steam') if enqueue else job_status(db,owner.id,kind=JOB,provider='steam'))
    return {'info':data,'status':state,'release':release}


class GameInfo(GameRatings):
    job=JOB
    parts=('info',)
    component_prefix='game_store_'
    source_type=GameStoreSource

    def retention(self,part):return timedelta(days=7)

    async def publish_component(self, db, work, app, part, value, *, expires_at=None):
        from core.game_release_dates import KEYS
        previous = (work.attributes or {}).get(ATTRIBUTE)
        content = {**value, 'steam_app_id': app}
        if (isinstance(previous, dict)
                and {key: item for key, item in previous.items() if key != 'fetched_at'}
                == {key: item for key, item in content.items() if key != 'fetched_at'}):
            content = previous
        catalogue.merge_fields(work,{'attributes':{ATTRIBUTE: content,
            **{key:value[key] for key in KEYS if key in value}}},'steam')
        if (expires_at is not None and (work.attributes or {}).get(ATTRIBUTE) == content
                and (work.field_sources or {}).get(f'attributes.{ATTRIBUTE}') == 'steam'
                and f'attributes.{ATTRIBUTE}' not in (work.protected_fields or ())):
            available = bool(content.get('requirements') or content.get('age_ratings') or content.get('release_date'))
            work.game_refresh_observations = {**(work.game_refresh_observations or {}), ATTRIBUTE: {
                'steam_app_id': app, 'state': 'available' if available else 'empty',
                'content_fetched_at': content.get('fetched_at'), 'fetched_at': value['fetched_at'],
                'expires_at': expires_at.replace(tzinfo=timezone.utc).timestamp(),
            }}


async def scheduler():
    from db import AsyncSessionLocal
    await run_scheduler(GameInfo(AsyncSessionLocal))
