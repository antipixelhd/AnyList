"""Shared Steam achievement catalogue; personal progress remains untouched."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import case,select,update,cast,Text,all_,func
from sqlalchemy.dialects.postgresql import insert,ARRAY,JSONB

from core import catalogue
from core.config import settings
from core.game_achievement_source import GameAchievementSource
from core.game_edition_sources import steam_store
from core.game_imdb_enrichment import now,request as admit,status as job_status
from core.game_ratings import GameRatings,app_id,run_scheduler
from core.game_tracking import achievement_metadata
from core.game_types import capabilities
from core.steam_cache import PUBLIC_KIND
from models.catalogue import MetadataSnapshot
from models.games import GameAchievement, GameEntry
from models.steam import SteamConnection

JOB='game_achievement_job'
PREFIX='game_achievement_'
SUMMARY_TTL = timedelta(days=7)
GLOBALS_TTL = timedelta(days=1)


def summary_is_fresh(previous, total):
    if total is None:
        return False
    if settings.steam_web_api_key:
        if not previous.get('schema_enabled') or previous.get('definitions_stale'):
            return False
        stamp = previous.get('schema_fetched_at') or previous.get('global_fetched_at')
    else:
        stamp = previous.get('global_fetched_at')
    if not isinstance(stamp, str):
        return False
    try:
        checked = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    return checked > now().replace(tzinfo=timezone.utc) - SUMMARY_TTL


def stored_catalogue(work, owner, app):
    if not capabilities(work.attributes).independent:
        owner, app = work, None
    availability,total,definitions=achievement_metadata(owner)
    previous=(owner.attributes or {}).get('achievement_catalogue') or {}
    valid=bool(app and (not previous.get('steam_app_id') or previous['steam_app_id']==app))
    data={'work_id':work.id,'steam_app_id':app,'availability':availability if valid else 'unknown',
        'total':total if valid else None,'definitions_available':definitions if valid else False}
    return {'catalogue':data,'status':{'state':'ready' if valid else 'unavailable','pending':False,
                                       'complete':valid and (definitions or total==0)}}


async def view(db,work,*,enqueue=False,include_store=False,store=None,summary=False,
               prefetched_jobs=None,pending_admissions=None):
    owner,app=work,None
    if capabilities(work.attributes).independent:
        if store is not None:
            owner,app=store
        elif include_store:
            owner,app=await steam_store(db,work)
        else:
            app=await app_id(db,work)
    stored = stored_catalogue(work, owner, app)
    data = stored['catalogue']
    total = data['total']
    previous=(owner.attributes or {}).get('achievement_catalogue') or {}
    valid=bool(app and (not previous.get('steam_app_id') or previous['steam_app_id']==app))
    if not app:return stored
    if summary and valid and summary_is_fresh(previous,total):
        return stored
    if prefetched_jobs is not None and owner.id == work.id and enqueue:
        from core.game_imdb_enrichment import defer_or_status
        reset_kinds = ()
        if previous.get('steam_app_id') and previous['steam_app_id'] != app:
            reset_kinds = (JOB, PREFIX + 'globals', PREFIX + 'schema')
        elif settings.steam_web_api_key and (not previous.get('schema_enabled') or previous.get('definitions_stale')):
            reset_kinds = (JOB, PREFIX + 'schema')
        state = defer_or_status(
            prefetched_jobs.get(f'steam:{JOB}'),
            kind=JOB, provider='steam', work_id=owner.id, entity_id=owner.id,
            pending_admissions=pending_admissions, reset_snapshot_kinds=reset_kinds,
        )
        return {'catalogue': data, 'status': state}
    # Installing a key enables schema enrichment immediately, without waiting
    # for a previous keyless capability observation to expire.
    if enqueue and settings.steam_web_api_key and (not previous.get('schema_enabled') or previous.get('definitions_stale')):
        await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='steam',
            MetadataSnapshot.entity_id==owner.id,MetadataSnapshot.kind.in_((JOB,PREFIX+'schema')),
            MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.next_attempt_at.is_(None),MetadataSnapshot.error_code.is_(None))
            .values(expires_at=None).execution_options(synchronize_session=False))
    if enqueue and previous.get('steam_app_id') and previous['steam_app_id']!=app:
        await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='steam',
            MetadataSnapshot.entity_id==owner.id,MetadataSnapshot.kind.in_((JOB,PREFIX+'globals',PREFIX+'schema')),
            MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.next_attempt_at.is_(None))
            .values(expires_at=None).execution_options(synchronize_session=False))
    state=await (admit(db,owner.id,kind=JOB,provider='steam') if enqueue else job_status(db,owner.id,kind=JOB,provider='steam'))
    return {'catalogue':data,'status':state}


async def apply_groups(db, work_id, app, groups):
    """Match by API identity. Unassigned definitions belong to the base game."""
    active = (GameAchievement.work_id == work_id, GameAchievement.app_id == app,
              GameAchievement.active.is_(True))
    assignments = {api: group for group in groups for api in group['members']}
    rows = (await db.execute(select(GameAchievement.id, GameAchievement.api_name,
        GameAchievement.group_id, GameAchievement.group_name, GameAchievement.group_order).where(*active))).all()
    grouped = any(row.api_name in assignments for row in rows)
    default = ('base', 'Base Game', 0) if grouped else (None, None, None)
    changes = []
    for row in rows:
        group = assignments.get(row.api_name)
        target = (group['id'], group['name'], group['order']) if group else default
        if target != (row.group_id, row.group_name, row.group_order):
            changes.append(dict(id=row.id, group_id=target[0], group_name=target[1], group_order=target[2]))
    for offset in range(0, len(changes), 500):
        await db.execute(update(GameAchievement), changes[offset:offset+500])


class GameAchievements(GameRatings):
    job=JOB
    parts=('globals','schema','groups')
    component_prefix=PREFIX
    source_type=GameAchievementSource

    def __init__(self,factory,source=None):
        super().__init__(factory,source)
        self.parts=type(self).parts if self.source.key else ('globals',)

    def retention(self,part):return GLOBALS_TTL if part=='globals' else SUMMARY_TTL

    async def publish_component(self, db, work, app, part, value, *, expires_at=None):
        if not capabilities(work.attributes).independent:raise catalogue.IdentityConflict('Achievements require an independent game')
        if 'attributes.achievement_catalogue' in (work.protected_fields or []):return
        if part == 'groups':
            await apply_groups(db, work.id, app, value['groups'])
            return
        if part=='schema' and value.get('available'):
            rows=value['definitions'];names=[row['api_name'] for row in rows]
            for offset in range(0,len(rows),200):
                batch=[{**row,'sort_order':offset+index,'work_id':work.id,'app_id':app,'active':True,'fetched_at':now()}
                    for index,row in enumerate(rows[offset:offset+200])]
                statement=insert(GameAchievement).values(batch)
                updated=await db.execute(statement.on_conflict_do_update(constraint='uq_game_achievement_identity',
                    set_={field:getattr(statement.excluded,field) for field in ('name','description','hidden','icon_url','locked_icon_url','sort_order','active','fetched_at')},
                    where=GameAchievement.work_id==work.id).returning(GameAchievement.id))
                if len(updated.all())!=len(batch):raise catalogue.IdentityConflict('Achievement belongs to a different game')
            await db.execute(update(GameAchievement).where(GameAchievement.work_id==work.id,
                GameAchievement.app_id==app,GameAchievement.api_name!=all_(cast(names,ARRAY(Text)))).values(active=False))
            # Definitions can arrive after the player's cached Steam response.
            # Project those flags now so the editable state is immediately complete.
            from core.steam_cache import sync_cached_unlocks
            owners = await db.execute(select(SteamConnection.user_id, SteamConnection.steam_id).join(
                GameEntry, GameEntry.user_id == SteamConnection.user_id).where(
                GameEntry.work_id == work.id, SteamConnection.imported.is_(True),
                SteamConnection.sync_achievements.is_(True), SteamConnection.selection.contains([app])))
            for user_id, steam_id in owners:
                await sync_cached_unlocks(db, user_id, steam_id, work.id, app)
        records=list(await db.scalars(select(MetadataSnapshot).where(
            MetadataSnapshot.provider=='steam',MetadataSnapshot.entity_id==work.id,
            MetadataSnapshot.kind.in_((PREFIX+'globals',PREFIX+'schema',PREFIX+'groups')),
            MetadataSnapshot.coverage['steam_app_id'].astext==app)))
        components={row.kind.removeprefix(PREFIX):row.payload for row in records}
        components[part]=value
        # A schema-only retry must also map new definitions from cached evidence.
        cached = components.get('groups') or {}
        if part == 'schema' and 'groups' in cached:
            await apply_groups(db, work.id, app, cached['groups'])
        global_data=components.get('globals') or {};schema=components.get('schema') or {}
        percentages=global_data.get('percentages') or {}
        names=list(percentages)
        for offset in range(0,len(names),500):
            batch={name:percentages[name] for name in names[offset:offset+500]}
            await db.execute(update(GameAchievement).where(GameAchievement.work_id==work.id,GameAchievement.app_id==app,
                GameAchievement.api_name.in_(batch)).values(global_percentage=case(batch,value=GameAchievement.api_name)))
        known_schema=schema.get('available') is True
        total=schema.get('total') if known_schema else global_data.get('total')
        # A newer player response can already observe a changed public schema.
        # An older cached schema/global refresh must not restore its old total.
        public = await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='steam',
            MetadataSnapshot.kind==PUBLIC_KIND,MetadataSnapshot.external_id==app))
        observed = (public.payload or {}) if public else {}
        total_stamp = (schema if known_schema else global_data).get('fetched_at') or ''
        public_newer=type(observed.get('achievement_total')) is int and observed.get('achievement_total_checked_at','') > total_stamp
        if public_newer:
            total=observed['achievement_total']
        elif type(total) is int:
            statement=insert(MetadataSnapshot).values(provider='steam',kind=PUBLIC_KIND,external_id=app,
                payload={'achievement_total':total,'achievement_total_checked_at':total_stamp})
            await db.execute(statement.on_conflict_do_update(constraint='uq_catalogue_snapshot',set_={
                'payload':func.coalesce(MetadataSnapshot.payload,cast('{}',JSONB)).op('||')(statement.excluded.payload)}))
        definitions_current=known_schema and schema.get('total')==total
        metadata={'status':'none' if total==0 else 'complete' if definitions_current else 'partial',
            'total':total,'definitions_complete':definitions_current,'steam_app_id':app,'source':'steam',
            'schema_enabled':bool(settings.steam_web_api_key),'language':'english',
            'fetched_at':value['fetched_at'],'global_fetched_at':global_data.get('fetched_at'),
            'schema_fetched_at':schema.get('fetched_at') if known_schema else None,
            'definitions_stale':known_schema and (not definitions_current or any(row.kind==PREFIX+'schema' and (row.error_code or not row.expires_at or row.expires_at<=now()) for row in records)),
            'total_source':'player_progress' if public_newer else 'schema' if known_schema else 'global_percentages'}
        catalogue.merge_fields(work,{'attributes':{'achievement_catalogue':metadata}},'steam')
        from core.steam_cache import merge_total
        if type(total) is int:
            merge_total(work,app,total,now())


async def scheduler():
    from db import AsyncSessionLocal
    await run_scheduler(GameAchievements(AsyncSessionLocal))
