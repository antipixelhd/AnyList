"""Independent private Games generations; shared public metadata, no providers."""
import asyncio
import logging
import uuid
from datetime import datetime,timedelta,timezone

from sqlalchemy import or_,select,update,text,func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import defer

from core.game_statistics_facts import load_facts,build_statistics
from core.list_categories import resolve
from core.tracking_access import authorize_profile_context, profile_context_query
from models import User, UserSettings
from models.game_statistics import GameStatsState

CONTRACT=6
SECTIONS=('overview','genres','developers','publishers','actors','staff')
log=logging.getLogger(__name__)


def now():return datetime.now(timezone.utc).replace(tzinfo=None)


GROUPS_SQL = """jsonb_array_elements(CASE WHEN jsonb_typeof(s.payload->:section)='array'
    THEN s.payload->:section ELSE '[]'::jsonb END)"""

# Rank the complete prepared section with three bounded sorts. Transfer each
# winning group once and keep explicit key arrays for the exact database order.
GROUP_RANKINGS_SQL = f"""(
    WITH groups AS MATERIALIZED (
        SELECT value,value->>'key' AS key,lower(value->>'label') AS label FROM {GROUPS_SQL}
    ), rankings AS MATERIALIZED (
        SELECT name,ARRAY(
            SELECT key FROM groups
            ORDER BY (value->>field)::numeric DESC NULLS LAST,label,key
            LIMIT 30
        ) AS keys
        FROM (VALUES ('count','games'),('mean_score','mean_score'),('time','recorded_seconds')) sort(name,field)
    ), winners AS (
        SELECT key,min(position) FILTER (WHERE name=:sort) AS selected_position
        FROM rankings CROSS JOIN LATERAL unnest(keys) WITH ORDINALITY AS item(key,position)
        GROUP BY key
    )
    SELECT jsonb_build_object(
           'data',coalesce(jsonb_agg(g.value ORDER BY w.selected_position)
                    FILTER (WHERE w.selected_position IS NOT NULL),'[]'::jsonb),
           'rankings',jsonb_build_object(
               'orders',(SELECT jsonb_object_agg(name,keys) FROM rankings),
               'additional_groups',coalesce(jsonb_agg(g.value ORDER BY g.key)
                   FILTER (WHERE w.selected_position IS NULL),'[]'::jsonb)
           ))
    FROM winners w JOIN groups g USING (key)
)"""


async def read(db,username,viewer,section='overview',*,sort='count',page=1,generation=None,include_sorts=False):
    if section not in SECTIONS:raise ValueError('Unknown Games statistics section')
    table=GameStatsState
    field={'count':'games','mean_score':'mean_score','time':'recorded_seconds'}.get(sort)
    if not field or type(page) is not int or not 1<=page<=5000:raise ValueError('Invalid Games statistics page')
    # Page is accepted for old bookmarks. Overview has no group rankings.
    bundled = include_sorts and section != 'overview'
    projection = GROUP_RANKINGS_SQL if bundled else f"""
        CASE WHEN :section='overview' THEN s.payload->'overview' ELSE
          (SELECT coalesce(jsonb_agg(p.value),'[]'::jsonb) FROM
            (SELECT value FROM {GROUPS_SQL}
             ORDER BY (value->>:sort_field)::numeric DESC NULLS LAST,lower(value->>'label'),value->>'key'
             LIMIT 30) p) END"""
    params = {'section':section, 'stats_viewer':viewer.id}
    params.update({'sort':sort} if bundled else {'sort_field':field})
    state = table.__table__.alias('s')
    s = state.c
    query = profile_context_query(username, viewer, include_preferences=False).add_columns(
        UserSettings.preferences['list_categories'].label('list_categories'),
        s.user_id.label('stats_user_id'), s.generation, s.source_revision, s.computed_source_revision,
        s.metadata_revision, s.contract_version, s.computed_at, s.lease_until, s.next_due_at, s.error_code,
        (func.jsonb_typeof(s.payload['overview']) == 'object').label('cached'),
        s.metadata_source_revision.label('current_metadata'),
        text(f"CASE WHEN users.id=:stats_viewer OR user_profiles.privacy_level='public' THEN {projection} END AS data"),
        text("CASE WHEN jsonb_typeof(s.payload->:section)='array' THEN jsonb_array_length(s.payload->:section) ELSE 0 END AS total"),
    ).outerjoin(UserSettings, UserSettings.user_id == User.id).outerjoin(state, s.user_id == User.id)
    row = (await db.execute(query, params)).one_or_none()
    header = authorize_profile_context(row, viewer)
    # Textual SQL projections are returned positionally by SQLAlchemy.
    projected, total = row[-2:]
    data = projected['data'] if bundled and projected is not None else projected
    ready=bool(row.stats_user_id is not None and row.cached and data is not None and row.contract_version==CONTRACT
        and row.source_revision==row.computed_source_revision and row.metadata_revision==row.current_metadata)
    if ready and generation is not None and generation!=row.generation:raise GameStatisticsChanged()
    if row.stats_user_id is None:
        from core import worker_signals
        await db.execute(insert(table).values(user_id=row.id).on_conflict_do_nothing())
        await worker_signals.notify(db, 'game_statistics')
        await db.commit()
    elif not ready and not row.error_code and row.next_due_at>now() and not (row.lease_until and row.lease_until>now()):
        # Source mutations already invalidate and queue their affected state.
        # A newly incompatible contract can expedite its next scheduled check.
        from core import worker_signals
        due=now()
        await db.execute(update(table).where(table.user_id==row.id,table.generation==row.generation,
            table.source_revision==row.source_revision,table.next_due_at>due,table.error_code.is_(None),
            or_(table.lease_until.is_(None),table.lease_until<=due)).values(next_due_at=due))
        await worker_signals.notify(db, 'game_statistics')
        await db.commit()
    return {'profile':header,'owner':header['owner'],'following':header['following'],
        'follows_you':header['follows_you'],'combine_lists':header['combine_lists'],
        'category_presentation':resolve(preferences={'list_categories':row.list_categories}),
        'domain':'game','section':section,'status':'ready' if ready else 'error' if row.error_code else 'pending',
        'generation':row.generation if ready else None,'computed_at':row.computed_at.replace(tzinfo=timezone.utc) if row.computed_at and ready else None,
        'refreshing':bool(row.lease_until and row.lease_until>now()),'data':data if ready else None,
        'rankings':projected['rankings'] if ready and bundled else None,'page':1,'total':min(30,total) if ready and section!='overview' else None,
        'has_more':False,
        'retry_after':max(3,min(60,int((row.next_due_at-now()).total_seconds())+1)) if row.next_due_at else 3}


class GameStatisticsChanged(ValueError):
    """A new generation requires restarting pagination."""


async def claim(factory):
    async with factory() as db,db.begin():
        found=(await db.execute(select(GameStatsState,(func.jsonb_typeof(GameStatsState.payload['overview'])=='object').label('cached')).options(defer(GameStatsState.payload)).where(
            GameStatsState.next_due_at<=now(),or_(GameStatsState.lease_until.is_(None),GameStatsState.lease_until<=now()))
            .order_by(GameStatsState.payload.is_(None).desc(),GameStatsState.next_due_at,GameStatsState.user_id).with_for_update(skip_locked=True).limit(1))).first()
        if not found:return None
        row,cached=found
        if cached and row.contract_version==CONTRACT and row.source_revision==row.computed_source_revision and row.metadata_source_revision==row.metadata_revision:
            row.next_due_at=now()+timedelta(hours=24,seconds=row.user_id%300);return {'skipped':True}
        token=str(uuid.uuid4());row.lease_token=token;row.lease_until=now()+timedelta(minutes=5)
        return {'user_id':row.user_id,'token':token}


async def compute(job,factory):
    async with factory() as db:
        await db.connection(execution_options={'isolation_level':'REPEATABLE READ'})
        row=await db.get(GameStatsState,job['user_id'],options=[defer(GameStatsState.payload)])
        if not row or row.lease_token!=job['token']:return None
        revision=row.metadata_source_revision
        source=row.source_revision
        facts,credits=await load_facts(db,row.user_id)
        payload=await asyncio.to_thread(build_statistics,facts,credits)
        return {'source_revision':source,'metadata_revision':revision,'payload':payload}


async def publish(job,result,factory):
    async with factory() as db,db.begin():
        row=await db.scalar(select(GameStatsState).options(defer(GameStatsState.payload)).where(
            GameStatsState.user_id==job['user_id']).with_for_update())
        if not row or row.lease_token!=job['token'] or row.lease_until<=now():return False
        revision=row.metadata_source_revision
        row.lease_token=row.lease_until=None
        if row.source_revision!=result['source_revision'] or revision!=result['metadata_revision']:
            row.next_due_at=now()+timedelta(seconds=1);return False
        row.payload=result['payload'];row.source_revision=result['source_revision']
        row.computed_source_revision=result['source_revision'];row.metadata_revision=revision
        row.generation+=1;row.contract_version=CONTRACT;row.computed_at=now()
        row.next_due_at=now()+timedelta(hours=24,seconds=row.user_id%300)
        row.attempts=0;row.error_code=None
        return True


async def release(job,factory,*,failed=False):
    async with factory() as db,db.begin():
        row=await db.scalar(select(GameStatsState).options(defer(GameStatsState.payload)).where(
            GameStatsState.user_id==job['user_id']).with_for_update())
        if row and row.lease_token==job['token']:
            row.lease_token=row.lease_until=None
            if failed:row.attempts+=1;row.error_code='calculation_failed'
            row.next_due_at=now()+timedelta(seconds=min(3600,30*2**min(row.attempts,6)) if failed else 1)


async def run_due(factory,limit=2):
    completed=0
    for _ in range(limit):
        job=await claim(factory)
        if not job:break
        if job.get('skipped'):continue
        try:
            result=await compute(job,factory)
            if result is not None and await publish(job,result,factory):completed+=1
        except asyncio.CancelledError:
            await release(job,factory);raise
        except Exception:
            log.warning('Game statistics calculation failed; source data retained')
            await release(job,factory,failed=True)
    return completed


async def scheduler():
    from db import AsyncSessionLocal
    from core.worker_signals import TopicWaiter
    waiter=TopicWaiter('game_statistics')
    while True:
        waiter.clear()
        completed=0
        try:completed=await run_due(AsyncSessionLocal)
        except asyncio.CancelledError:raise
        except Exception:log.warning('Game statistics queue is temporarily unavailable')
        if completed>=2:
            await asyncio.sleep(2.0)
            continue
        await waiter.wait(30)
