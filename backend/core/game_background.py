"""One idle-time feeder for the canonical Games mapping pipeline.

Games establish bounded contributor demand. Contributor careers do not expand
the graph recursively. All evidence, bindings and cursors remain canonical.
"""
import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Float, String, cast, delete, func, or_, select, text, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import aliased

from core.config import settings
from core.game_work import Priority, now, work_context, wake, _lock_key
from core.local_authority import is_local
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
from models.game_runner import GameMapperEdge, GameMapperInterest, GameMapperItem, GameMapperState
from models.games import GameChildState, GameEntry, GameFavorite

log = logging.getLogger(__name__)
CLASSES = {1:'Lists', 2:'Viewed games', 3:'Browse highlights'}
_FORBIDDEN_CODES = ('forbidden', 'not_entitled', 'missing_credentials', 'local_authority_only')
_FORBIDDEN_FIRST_DELAY_SECONDS = 6 * 3600
_FORBIDDEN_BACKOFF_DELAY_SECONDS = 30 * 86400


def _forbidden_retry_state(previous_error: str | None, code: str, retry_after: float | int = 0) -> tuple[str, int]:
    """Escalate to a long per-entry backoff after 2 forbidden responses."""
    if code in _FORBIDDEN_CODES:
        already_forbidden = bool(previous_error and (previous_error == code or previous_error.startswith(f'{code}:')))
        if already_forbidden:
            return f'{code}:backoff', max(_FORBIDDEN_BACKOFF_DELAY_SECONDS, int(retry_after or 0))
        return code, max(_FORBIDDEN_FIRST_DELAY_SECONDS, int(retry_after or 0))
    min_delay = 300 if code == 'rate_limited' else 60
    return code, max(min_delay, int(retry_after or 0))
_wake=None
RELEASE_SOURCE='release-week:'


async def release_week(db,native,stamp):
    return bool(await db.scalar(select(GameMapperInterest.game).where(
        GameMapperInterest.game==str(native),GameMapperInterest.source.startswith(RELEASE_SOURCE),
        GameMapperInterest.expires_at>stamp).limit(1)))


def wake_runner():
    from core import worker_signals
    if _wake is not None:_wake.set()
    worker_signals.wake('game_background')


async def feed_lock(db):
    # Interest changes and their cached graph weights publish atomically.
    # This transaction never owns provider work.
    if not db.info.get('game_feed_lock'):
        await db.execute(text('SELECT pg_advisory_xact_lock(:key)'),{'key':_lock_key('game-mapper-feed')})
        transaction=db.get_transaction()
        db.info['game_feed_lock']=transaction
    elif db.info['game_feed_lock'] is not db.get_transaction():
        db.info.pop('game_feed_lock',None)
        await feed_lock(db)


async def state(db):
    await db.execute(insert(GameMapperState).values(id=1,enabled=True,payload={}).on_conflict_do_nothing())
    runner = await db.get(GameMapperState,1,populate_existing=True)
    # Local IGDB data is authoritative, so the mapper's persisted control flag
    # must never leave it enabled. The worker still runs for IMDb and
    # contributor enrichment below.
    if is_local('igdb') and runner.enabled:
        runner.enabled = False
    return runner


async def add_items(db, kind, values):
    """Public identity is the queue identity; repeated observations are idempotent."""
    if not values:return
    await feed_lock(db)
    rows=[{'key':f'{kind}:{native}','kind':kind,'native':str(native),'entity_id':entity,
        'category':4,'weight':1,'counts':{'4':1},'next_at':now(),'processed':0} for native,entity in sorted(set(values))]
    statement=insert(GameMapperItem).values(rows)
    await db.execute(statement.on_conflict_do_update(index_elements=['key'],
        set_={'entity_id':func.coalesce(GameMapperItem.entity_id,statement.excluded.entity_id)}))


async def observe(db, games, *, category, source, user_id=None, ttl=timedelta(days=30), expires_at=None):
    games=list({str(native):entity for native,entity in games if str(native).isdigit()}.items())
    if not games:return
    expires_at=expires_at or now()+ttl
    fresh=(await db.execute(select(GameMapperInterest.game).where(GameMapperInterest.source==source,
        GameMapperInterest.game.in_([native for native,_ in games]),GameMapperInterest.category==category,
        GameMapperInterest.expires_at>expires_at-min(timedelta(hours=1),ttl/2)))).scalars().all()
    if len(fresh)==len(games):return
    await feed_lock(db)
    await add_items(db,'game',games)
    statement=insert(GameMapperInterest).values([{'source':source,'game':native,'category':category,
        'user_id':user_id,'expires_at':expires_at} for native,_ in games])
    await db.execute(statement.on_conflict_do_update(index_elements=['source','game'],
        set_={'expires_at':statement.excluded.expires_at,'category':category}))
    await refresh_weights(db,[native for native,_ in games])
    wake()
    wake_runner()


_UPSERT_LIST_INTERESTS = text("""
    INSERT INTO game_mapper_interests (source, game, category, user_id, expires_at)
    SELECT 'list:' || incoming.user_id, incoming.game, 1, incoming.user_id, :expires_at
    FROM jsonb_to_recordset(CAST(:interests AS jsonb)) AS incoming(user_id integer, game text)
    ON CONFLICT (source, game) DO UPDATE
    SET category = excluded.category, expires_at = excluded.expires_at
    WHERE game_mapper_interests.category != 1 OR game_mapper_interests.expires_at <= :refresh_before
    RETURNING game
""")


async def observe_list_batch(db, rows, *, removed):
    works = {native: work for _, _, work, native in rows if native.isdigit()}
    pairs = {(user, native) for _, user, _, native in rows if native in works}
    changed = set()
    if pairs:
        expires_at = now() + timedelta(days=1)
        changed = set(await db.scalars(_UPSERT_LIST_INTERESTS, {
            'interests': json.dumps([{'user_id': user, 'game': native} for user, native in sorted(pairs)]),
            'expires_at': expires_at,
            'refresh_before': expires_at - timedelta(hours=1),
        }))
        await add_items(db, 'game', [(native, works[native]) for native in changed])
    await refresh_weights(db, sorted(changed.union(removed)))
    if changed:
        wake()
        wake_runner()


async def refresh_weights(db, natives, *, extra_targets=()):
    if not natives:return
    await feed_lock(db)
    stamp=now()
    rows=(await db.execute(select(GameMapperInterest.game,GameMapperInterest.category,
        func.count(func.distinct(func.coalesce(cast(GameMapperInterest.user_id,String),GameMapperInterest.source))))
        .where(GameMapperInterest.game.in_(natives),GameMapperInterest.expires_at>stamp)
        .group_by(GameMapperInterest.game,GameMapperInterest.category))).all()
    counts={native:{} for native in natives}
    for native,category,count in rows:counts[native][str(category)]=count
    await write_weights(db,{f'game:{native}':values for native,values in counts.items()})
    targets=sorted(set(extra_targets)|set(await db.scalars(select(GameMapperEdge.target).where(GameMapperEdge.game.in_(natives)).distinct())))
    if not targets:return
    game=aliased(GameMapperItem)
    rows=(await db.execute(select(GameMapperEdge.target,game.counts).join(game,game.key=='game:'+GameMapperEdge.game)
        .where(GameMapperEdge.target.in_(targets)))).all()
    combined={target:{} for target in targets}
    for target,values in rows:
        for category,count in values.items():combined[target][category]=combined[target].get(category,0)+count
    await write_weights(db,combined)


async def write_weights(db,counts):
    values=[]
    for key,weights in counts.items():
        category=min(map(int,weights),default=4)
        values.append({'key':key,'counts':weights,'category':category,'weight':weights.get(str(category),0)})
    if values:
        await db.execute(text('''UPDATE game_mapper_items AS item SET counts=value.counts,
            category=value.category,weight=value.weight FROM jsonb_to_recordset(CAST(:values AS jsonb))
            AS value(key text,counts jsonb,category integer,weight integer) WHERE item.key=value.key'''),
            {'values':json.dumps(values)})


async def observe_work(work_id, engine, user_id, category=2, *, removed=False):
    """Post-response hook; no provider calls and no request-owned transaction."""
    from core.game_source_cache import session_factory
    async with session_factory(engine)() as db:
        native=await db.scalar(select(CatalogueIdentity.external_id).join(CatalogueEntity,
            CatalogueEntity.id==CatalogueIdentity.entity_id).where(CatalogueIdentity.entity_id==work_id,
            CatalogueIdentity.namespace=='igdb.game',or_(CatalogueEntity.attributes['igdb_id'].astext.is_(None),
                CatalogueIdentity.external_id==CatalogueEntity.attributes['igdb_id'].astext)))
        if not native:return
        source=f'{"list" if category==1 else "view"}:{user_id}'
        if category==1:
            removed=not await db.scalar(select(or_(
                select(GameEntry.id).where(GameEntry.user_id==user_id,GameEntry.work_id==work_id).exists(),
                select(GameChildState.id).where(GameChildState.user_id==user_id,GameChildState.work_id==work_id,GameChildState.base_entry_id.is_not(None)).exists(),
                select(GameFavorite.user_id).where(GameFavorite.user_id==user_id,GameFavorite.work_id==work_id).exists())))
        if removed:
            await feed_lock(db)
            await db.execute(delete(GameMapperInterest).where(GameMapperInterest.source==source,GameMapperInterest.game==native))
            await refresh_weights(db,[native])
        else:
            await observe(db,[(native,work_id)],category=category,source=source,user_id=user_id)
        await db.commit()


async def observe_browse(engine, user_id, category, cards):
    from core.game_source_cache import session_factory
    async with session_factory(engine)() as db:
        source=f'browse:{user_id}:{category}'
        rows=(await db.execute(select(GameMapperInterest.game,GameMapperInterest.expires_at).where(GameMapperInterest.source==source))).all()
        desired={str(card['igdb_id']) for card in cards[:6]}
        if {row.game for row in rows}==desired and all(row.expires_at>now()+timedelta(hours=1) for row in rows):return
        await feed_lock(db)
        previous=list(await db.scalars(select(GameMapperInterest.game).where(GameMapperInterest.source==source)))
        await db.execute(delete(GameMapperInterest).where(GameMapperInterest.source==source))
        await observe(db,[(str(card['igdb_id']),card.get('id')) for card in cards[:6]],category=3,
            source=source,user_id=user_id,ttl=timedelta(hours=2))
        await refresh_weights(db,previous)
        await db.commit()


class GameBackground:
    def __init__(self,sessions):
        from core.game_browse_sources import GameBrowseSources
        from core.game_imdb_enrichment import GameIMDbEnrichment
        from core.game_imdb_person import GameIMDbPersonEnrichment
        from core.game_imdb_discovery import GamePersonDiscovery
        from core.game_company_works import GameCompanyWorks
        self.sessions=sessions
        self.lock_engine = None
        self.sources=GameBrowseSources(sessions)
        self.credits=GameIMDbEnrichment(sessions,page_budget=1)
        self.people=GameIMDbPersonEnrichment(sessions,page_budget=1)
        self.discovery=GamePersonDiscovery(sessions)
        self.companies=GameCompanyWorks(sessions,page_budget=1)

    async def seed_lists(self,db,runner):
        payload=dict(runner.payload)
        stamp=now().isoformat()
        seed_due=payload.get('lists_due','')<=stamp
        cleanup_due=payload.get('cleanup_due','')<=stamp
        if not seed_due and not cleanup_due:
            return False
        await feed_lock(db)
        from sqlalchemy import tuple_
        phase=payload.get('list_source',0)
        model=(GameEntry,GameChildState,GameFavorite)[phase]
        order=(model.user_id,model.work_id) if phase==2 else (model.id,)
        cursor=payload.get('list_cursor',0)
        after=tuple_(*order)>tuple(cursor) if phase==2 and isinstance(cursor,list) else model.user_id>0 if phase==2 else model.id>cursor
        canonical_id = CatalogueEntity.attributes['igdb_id'].astext
        # Keep the ordered list scan outside the identity join. Flattening the
        # join can scan and sort an entire library before applying the limit.
        identity = (select(CatalogueIdentity.external_id).select_from(CatalogueIdentity)
            .join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
            .where(CatalogueIdentity.entity_id == model.work_id, CatalogueIdentity.namespace == 'igdb.game',
                   or_(canonical_id.is_(None), CatalogueIdentity.external_id == canonical_id))
            .correlate(model).offset(0).lateral())
        query = select(order[-1], model.user_id, model.work_id, identity.c.external_id).select_from(model).join(identity, true())
        if phase==1:query=query.where(GameChildState.base_entry_id.is_not(None))
        rows=(await db.execute(query.where(after).order_by(*order).limit(250))).all() if seed_due else []
        # Validate removals from imports/account deletion too, without loading libraries.
        removed=[]
        if cleanup_due:
            work=select(CatalogueIdentity.entity_id).where(CatalogueIdentity.namespace=='igdb.game',
                CatalogueIdentity.external_id==GameMapperInterest.game).correlate(GameMapperInterest).scalar_subquery()
            existing=or_(select(GameEntry.id).where(GameEntry.user_id==GameMapperInterest.user_id,GameEntry.work_id==work).exists(),
                select(GameChildState.id).where(GameChildState.user_id==GameMapperInterest.user_id,GameChildState.work_id==work,
                    GameChildState.base_entry_id.is_not(None)).exists(),
                select(GameFavorite.user_id).where(GameFavorite.user_id==GameMapperInterest.user_id,GameFavorite.work_id==work).exists())
            scan=select(GameMapperInterest.source,GameMapperInterest.game,existing.label('present')).where(GameMapperInterest.category==1)
            if payload.get('cleanup_cursor'):
                scan=scan.where(tuple_(GameMapperInterest.source,GameMapperInterest.game)>tuple(payload['cleanup_cursor']))
            batch=(await db.execute(scan.order_by(GameMapperInterest.source,GameMapperInterest.game).limit(250))).all()
            stale=[(row.source,row.game) for row in batch if not row.present]
            if stale:
                await db.execute(delete(GameMapperInterest).where(tuple_(GameMapperInterest.source,GameMapperInterest.game).in_(stale)))
                removed=[native for _,native in stale]
            payload['cleanup_cursor']=[batch[-1].source,batch[-1].game] if len(batch)==250 else None
            payload['cleanup_due']=(now()+timedelta(seconds=0 if len(batch)==250 else 600)).isoformat()
        await observe_list_batch(db, rows, removed=removed)
        if rows:
            payload['list_cursor']=[rows[-1][1],rows[-1][2]] if phase==2 else rows[-1][0]
        if seed_due and len(rows)<250:
            payload.update(list_cursor=0,list_source=(phase+1)%3,
                lists_due=(now()+timedelta(seconds=600 if phase==2 else 0)).isoformat())
        runner.payload=payload
        return bool(rows)

    async def seed_browse(self,runner,*,highlights=False):
        """Refresh one six-card highlight, or advance a durable catalogue cursor."""
        from core.game_browse import GameBrowse, CATEGORIES, filters
        payload=dict(runner.payload)
        category=list(CATEGORIES)[payload.get('browse_category',0)%len(CATEGORIES)]
        if highlights:
            browse=GameBrowse(self.sources)
            query=await filters(self.sources,category=category)
            page=await browse.page(query,limit=6)
            cards=page['rows']
            changes={'browse_category':payload.get('browse_category',0)+1,
                'highlights_due':(now()+timedelta(seconds=1 if payload.get('browse_category',0)<5 else 120)).isoformat()}
        else:
            offset=payload.get('catalogue_offset',0)
            if offset<=10000:
                data=(await self.sources.catalogue_feed('popular',offset=offset))['data']
                cards=data['rows']
                changes={'catalogue_offset':data['next_offset'] if data['has_more'] else 10001}
                advance=True
            else:
                if is_local('igdb'):
                    async with self.sessions() as db:
                        stored=await db.get(GameMapperState,1)
                        stored.payload={**stored.payload,'browse_due':(now()+timedelta(hours=1)).isoformat()}
                        await db.commit()
                    return
                # Ranked feeds have finite windows. Keyset traversal eventually
                # reaches the rest without deep offsets or expiring UI cursors.
                from core.game_browse_sources import CARD_FIELDS, card
                raw=await self.sources.igdb('games',f'fields {CARD_FIELDS}; where id>{int(payload.get("catalogue_id",0))}; sort id asc; limit 100;')
                cards=[value for row in raw if (value:=card(row)) and not value['is_erotic']]
                changes={'catalogue_id':max((row['id'] for row in raw),default=payload.get('catalogue_id',0))}
                advance=bool(raw)
            changes['browse_due']=(now()+timedelta(seconds=1 if advance else 3600)).isoformat()
        async with self.sessions() as db:
            await feed_lock(db)
            if highlights:
                old=list(await db.scalars(select(GameMapperInterest.game).where(GameMapperInterest.source==f'highlight:{category}')))
                await db.execute(delete(GameMapperInterest).where(GameMapperInterest.source==f'highlight:{category}'))
                await observe(db,[(str(card['igdb_id']),None) for card in cards],category=3,
                    source=f'highlight:{category}',ttl=timedelta(hours=2))
                await refresh_weights(db,old)
            else:
                await observe(db,[(str(card['igdb_id']),None) for card in cards],category=4,
                    source='catalogue',ttl=timedelta(days=3650))
            stored=await db.get(GameMapperState,1)
            stored.payload={**stored.payload,**changes}
            await db.commit()

    async def seed_releases(self,runner):
        """Scan one bounded page of qualifying first-week releases each turn."""
        if is_local('igdb'):
            async with self.sessions() as db:
                stored=await db.get(GameMapperState,1)
                stored.payload={**stored.payload,'releases_due':(now()+timedelta(days=1)).isoformat()}
                await db.commit()
            return
        from core.game_browse_policy import accepts
        from core.game_browse_sources import DISCOVERY_CARD_FIELDS, card, positive
        stamp=now()
        payload=dict(runner.payload)
        scan=payload.get('release_scan') or {'day':stamp.date().isoformat(),'after':0,'seen':[]}
        last=date.fromisoformat(scan['day'])
        first=last-timedelta(days=6)
        begin=int(datetime.combine(first,datetime.min.time(),tzinfo=timezone.utc).timestamp())
        end=int(datetime.combine(last+timedelta(days=1),datetime.min.time(),tzinfo=timezone.utc).timestamp())
        rows=await self.sources.igdb('games',f'fields {DISCOVERY_CARD_FIELDS}; where version_parent=null '
            f'& game_type=(0,3,4,8,9,10,11) & first_release_date>={begin} & first_release_date<{end} '
            f'& (rating_count>=5 | hypes>=2) & id>{scan["after"]}; sort id asc; limit 100;')
        if (not isinstance(rows,list) or len(rows)>100 or any(not isinstance(row,dict)
                or not positive(row.get('id')) or row['id']<=scan['after'] for row in rows)
                or len({row['id'] for row in rows})!=len(rows)):
            from core.catalogue_providers import ProviderError
            raise ProviderError('bad_response')
        grouped={}
        for raw in rows:
            value=card(raw)
            if not value or value['is_erotic'] or not accepts(value,{'ratings':5,'follows':2}):continue
            try:released=date.fromisoformat(value['release_date'])
            except (TypeError,ValueError):continue
            if not first<=released<=min(last,stamp.date()):continue
            grouped.setdefault(released,[]).append((str(value['igdb_id']),None))
        async with self.sessions() as db:
            games=[game for values in grouped.values() for game in values]
            scan['seen']=sorted(set(scan.get('seen',[]))|{native for native,_ in games})
            await observe(db,games,category=4,source='catalogue',ttl=timedelta(days=3650))
            for released,values in grouped.items():
                expires=datetime.combine(released+timedelta(days=7),datetime.min.time())
                if expires>stamp:
                    await observe(db,values,category=3,source=RELEASE_SOURCE+released.isoformat(),
                        ttl=expires-stamp,expires_at=expires)
            if games:
                natives=[native for native,_ in games]
                await db.execute(update(GameMapperItem).where(GameMapperItem.kind=='game',
                    GameMapperItem.native.in_(natives)).values(next_at=func.least(GameMapperItem.next_at,stamp)))
                known=select(CatalogueIdentity.entity_id).where(CatalogueIdentity.namespace=='igdb.game',
                    CatalogueIdentity.external_id.in_(natives))
                from core.game_imdb_enrichment import JOB
                await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='imdb',
                    MetadataSnapshot.kind==JOB,MetadataSnapshot.entity_id.in_(known),
                    MetadataSnapshot.coverage['complete'].as_boolean().is_(True),
                    MetadataSnapshot.expires_at.is_not(None),MetadataSnapshot.next_attempt_at.is_(None))
                    .values(expires_at=func.least(MetadataSnapshot.expires_at,
                        MetadataSnapshot.fetched_at+text("INTERVAL '1 day'"))))
            stored=await db.get(GameMapperState,1)
            if len(rows)==100:
                scan['after']=max(row['id'] for row in rows)
                changes={'release_scan':scan,'releases_due':stamp.isoformat()}
            else:
                missing=select(GameMapperInterest.game).where(
                    GameMapperInterest.source.startswith(RELEASE_SOURCE),
                    GameMapperInterest.game.not_in(scan['seen']))
                retired=list(await db.scalars(missing.distinct()))
                await db.execute(delete(GameMapperInterest).where(
                    GameMapperInterest.source.startswith(RELEASE_SOURCE),
                    GameMapperInterest.game.not_in(scan['seen'])))
                await refresh_weights(db,retired)
                changes={'release_scan':None,'releases_due':(stamp+timedelta(days=1)).isoformat()}
            stored.payload={**stored.payload,**changes}
            await db.commit()

    async def canonical_job(self,provider,kind,native,entity,service):
        from core.game_imdb_enrichment import request, snapshot
        async with self.sessions() as db:
            await request(db,native,kind=kind,provider=provider,entity_id=entity)
            row=(await db.execute(snapshot(kind,native,provider=provider).with_only_columns(
                MetadataSnapshot.next_attempt_at,MetadataSnapshot.lease_until,MetadataSnapshot.expires_at,
                MetadataSnapshot.error_code))).one_or_none()
            await db.commit()
        if not row:return now()+timedelta(days=1)
        if row.lease_until and row.lease_until>now():return now()+timedelta(seconds=2)
        if row.next_attempt_at:
            if row.next_attempt_at>now():return row.next_attempt_at
            # The automatic runner owns one stage globally and deliberately
            # bypasses FIFO service semaphores. Canonical DB leases still fence it.
            await service._run(native)
            async with self.sessions() as db:
                row=(await db.execute(snapshot(kind,native,provider=provider).with_only_columns(
                    MetadataSnapshot.next_attempt_at,MetadataSnapshot.expires_at,MetadataSnapshot.error_code))).one()
            if row.error_code:
                from core.catalogue_providers import ProviderError
                raise ProviderError(row.error_code,max(1,((row.next_attempt_at or row.expires_at or now()+timedelta(hours=1))-now()).total_seconds()))
            if row.next_attempt_at:return max(now(),row.next_attempt_at)
        return row.expires_at or now()+timedelta(days=1)

    async def game(self,item):
        from core import catalogue
        from core.catalogue_normalize import normalize_igdb
        from core.game_company_works import prepare_primary_game
        from core.game_company_source import FIELDS
        from core.game_browse_policy import accepts, evidence, policy
        from core.game_types import capabilities, mobile_only
        from core.game_imdb_enrichment import JOB, snapshot
        if is_local('igdb'):
            async with self.sessions() as db:
                entity = await db.scalar(
                    select(CatalogueEntity)
                    .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
                    .where(
                        CatalogueIdentity.namespace == 'igdb.game',
                        CatalogueIdentity.external_id == str(item.native),
                    )
                    .limit(1)
                )
            if not entity:
                return now() + timedelta(days=7)
            attrs = entity.attributes or {}
            if mobile_only(attrs) or attrs.get('version_parent') or not capabilities(attrs).searchable:
                async with self.sessions() as db:
                    await feed_lock(db)
                    old=list(await db.scalars(select(GameMapperEdge.target).where(GameMapperEdge.game==item.native)))
                    await db.execute(delete(GameMapperEdge).where(GameMapperEdge.game==item.native))
                    await refresh_weights(db,[item.native],extra_targets=old)
                    await db.commit()
                return now()+timedelta(days=30)
            if item.entity_id != entity.id:
                async with self.sessions() as db:
                    await feed_lock(db)
                    stored=await db.get(GameMapperItem,item.key);stored.entity_id=entity.id
                    item.entity_id=entity.id
                    await db.commit()
            primary_due=now()+timedelta(days=7)
            engagement=evidence(attrs)
        else:
            async def load():
                return {'rows':await self.sources.igdb('games',f'fields {FIELDS},rating_count,hypes,involved_companies.publisher,involved_companies.company.name,involved_companies.company.logo.url; where id={int(item.native)}; limit 1;'), 'engagement_version': 1}
            cached=await self.sources.cache.get('igdb','game_mapper_primary',item.native,load,ttl=timedelta(days=7),
                max_stale=timedelta(days=30),accept=lambda data: data.get('engagement_version') == 1)
            rows=cached['data']['rows']
            if not rows:return now()+timedelta(days=7)
            doc=normalize_igdb(rows[0])
            if mobile_only(rows[0]) or rows[0].get('version_parent') or not capabilities(doc['work']['attributes']).searchable:
                async with self.sessions() as db:
                    await feed_lock(db)
                    old=list(await db.scalars(select(GameMapperEdge.target).where(GameMapperEdge.game==item.native)))
                    await db.execute(delete(GameMapperEdge).where(GameMapperEdge.game==item.native))
                    await refresh_weights(db,[item.native],extra_targets=old)
                    await db.commit()
                return now()+timedelta(days=30)
            if item.entity_id is None or item.checked_at is None or cached['fetched_at']>item.checked_at.isoformat():
                async with self.sessions() as db:
                    await catalogue.write_lock(db)
                    doc['work']=await prepare_primary_game(db,doc['work'])
                    work=await catalogue.ingest_document(db,doc,'igdb')
                    await db.commit()
                # The canonical root publishes before its scheduling hint. Holding
                # its row lock while updating this FK can invert an observer's locks.
                async with self.sessions() as db:
                    await feed_lock(db)
                    stored=await db.get(GameMapperItem,item.key);stored.entity_id=work.id
                    item.entity_id=work.id
                    await db.commit()
            primary_due=now()+timedelta(minutes=1) if cached.get('stale') else datetime.fromisoformat(cached['fetched_at'])+timedelta(days=7)
            engagement=evidence(rows[0])
        from core.game_imdb_bindings import verified_bindings
        bindings = verified_bindings().subquery()
        async with self.sessions() as db:
            verified = await db.scalar(select(bindings.c.work_id).where(bindings.c.work_id == item.entity_id))
        deadline=primary_due
        if verified:
            deadline=min(deadline,await self.canonical_job('imdb',JOB,item.entity_id,item.entity_id,self.credits))
        elif not accepts(engagement, policy({})):
            return primary_due
        async with self.sessions() as db:
            await feed_lock(db)
            job=(await db.execute(snapshot(JOB,item.entity_id).with_only_columns(
                MetadataSnapshot.next_attempt_at,MetadataSnapshot.lease_until))).one_or_none()
            if job and (job.next_attempt_at or job.lease_until and job.lease_until>now()):return deadline
            from core.game_credit_projection import displayed_credits
            from core.game_principal_credits import select_credits, ACTING
            credits=await displayed_credits(db,item.entity_id)
            rows=[{'id':person.canonical_person_id or person.canonical_company_id or person.id,
                'kind':person.kind,'role':credit.role,'role_label':credit.role_label,'position':credit.position,
                'attributes':credit.attributes,'character_label':credit.character_label} for credit,person in credits]
            chosen=select_credits(rows)
            cast_ids=list(dict.fromkeys(row['id'] for row in chosen if row['kind']=='person' and row['role'] in ACTING))[:8]
            crew=list(dict.fromkeys(row['id'] for row in chosen if row['kind']=='person' and row['role'] not in ACTING))[:8]
            if len(crew)<8:
                from core.game_credit_roles import ACTING as ALL_ACTING
                crew=list(dict.fromkeys([*crew,*(row['id'] for row in rows if row['kind']=='person'
                    and row['role'] not in ALL_ACTING and not row['attributes'].get('uncredited')
                    and not (row['attributes'].get('game_role') or {}).get('uncredited'))]))[:8]
            company_rows=[row for row in chosen if row['kind']=='organization']
            leads=[next((row['id'] for row in company_rows if row['role']==role),None) for role in ('developer','publisher')]
            companies=list(dict.fromkeys([*(value for value in leads if value),*(row['id'] for row in company_rows)]))[:2]
            people=set(cast_ids+crew)
            identities=(await db.execute(select(CatalogueIdentity.entity_id,CatalogueIdentity.namespace,CatalogueIdentity.external_id)
                .where(CatalogueIdentity.entity_id.in_(people|set(companies)),CatalogueIdentity.namespace.in_(('imdb.person','igdb.company'))))).all()
            targets=[]
            for entity,namespace,native in identities:
                kind='person' if namespace=='imdb.person' else 'studio'
                if entity not in (people if kind=='person' else companies):continue
                await add_items(db,kind,[(native,entity)])
                targets.append(f'{kind}:{native}')
            previous=list(await db.scalars(select(GameMapperEdge.target).where(GameMapperEdge.game==item.native)))
            await db.execute(delete(GameMapperEdge).where(GameMapperEdge.game==item.native))
            if targets:
                await db.execute(insert(GameMapperEdge).values([{'game':item.native,'target':target} for target in sorted(set(targets))]).on_conflict_do_nothing())
            await refresh_weights(db,[item.native],extra_targets=previous)
            await db.commit()
        return deadline

    async def contributor(self,item):
        if item.kind=='studio':
            if is_local('igdb'):
                return now()+timedelta(days=7)
            from core.game_company_works import JOB
            return await self.canonical_job('igdb',JOB,item.native,item.entity_id,self.companies)
        if not settings.game_background_imdb_person_enabled:
            return now()+timedelta(days=30)
        from core.game_imdb_person import JOB, COMPONENT
        deadline=await self.canonical_job('imdb',JOB,item.native,item.entity_id,self.people)
        from core.game_imdb_discovery import JOB as DISCOVERY
        from core.game_imdb_enrichment import snapshot
        async with self.sessions() as db:
            component=(await db.execute(snapshot(COMPONENT,item.native).with_only_columns(
                MetadataSnapshot.payload['generation'].astext,MetadataSnapshot.coverage['unmapped_games'].as_integer()))).one_or_none()
            previous=await db.scalar(snapshot(DISCOVERY,item.native).with_only_columns(MetadataSnapshot.id))
            if component and component[0] and (component[1] or previous):
                from core.game_imdb_discovery import request
                await request(db,item.native,component[0],item.entity_id)
                await db.commit()
            job=(await db.execute(snapshot(DISCOVERY,item.native).with_only_columns(
                MetadataSnapshot.next_attempt_at,MetadataSnapshot.expires_at))).one_or_none()
        if job and job.next_attempt_at:
            if job.next_attempt_at<=now():
                await self.discovery._run(item.native)
            async with self.sessions() as db:
                job=(await db.execute(snapshot(DISCOVERY,item.native).with_only_columns(
                    MetadataSnapshot.next_attempt_at,MetadataSnapshot.expires_at,MetadataSnapshot.error_code))).one()
            if job.error_code:
                from core.catalogue_providers import ProviderError
                raise ProviderError(job.error_code,max(1,((job.next_attempt_at or now()+timedelta(hours=1))-now()).total_seconds()))
            if job.next_attempt_at:return max(now(),job.next_attempt_at)
        return min(deadline,job.expires_at) if job and job.expires_at else deadline

    @asynccontextmanager
    async def runner_lock(self):
        if self.lock_engine is None:
            self.lock_engine = create_async_engine(
                self.sessions.kw['bind'].url,
                pool_size=1,
                max_overflow=0,
                pool_pre_ping=True,
                isolation_level='AUTOCOMMIT',
                skip_autocommit_rollback=True,
                connect_args={'server_settings': {'application_name': 'anylist-game-mapper-lock'}},
            )
        key = {'key': _lock_key('game-background-runner')}
        # A session lock keeps the same cross-process exclusion as the old
        # transaction lock. Its dedicated socket stays idle during provider work.
        async with self.lock_engine.connect() as connection:
            try:
                acquired = await connection.scalar(text('SELECT pg_try_advisory_lock(:key)'), key)
            except BaseException:
                await connection.invalidate()
                raise
            try:
                yield acquired
            finally:
                if acquired:
                    try:
                        if not await connection.scalar(text('SELECT pg_advisory_unlock(:key)'), key):
                            raise RuntimeError('Games mapper lost its advisory lock')
                    except BaseException:
                        # The lock must never be returned to the pool still held.
                        await connection.invalidate()
                        raise

    async def tick(self):
        if not settings.game_background_mapper_enabled:return False
        async with self.runner_lock() as acquired:
            if not acquired:return False
            async with self.sessions() as db:
                runner=await state(db)
                if not runner.enabled and not is_local('igdb'):return False
                runner.heartbeat=now()
                runner.lease_token=uuid.uuid4().hex;runner.lease_until=now()+timedelta(minutes=2)
                seeded=await self.seed_lists(db,runner)
                await db.commit()
                # Cheap bounded housekeeping follows the same relevance graph.
                expired=list(await db.scalars(select(GameMapperInterest.game).where(GameMapperInterest.expires_at<=now()).limit(250)))
                if expired:
                    await feed_lock(db)
                    await db.execute(delete(GameMapperInterest).where(GameMapperInterest.game.in_(expired),GameMapperInterest.expires_at<=now()))
                    await refresh_weights(db,expired)
                due_filters=[GameMapperItem.next_at<=now(),GameMapperItem.weight>0]
                if not settings.game_background_imdb_person_enabled:
                    due_filters.append(GameMapperItem.kind!='person')
                item=await db.scalar(select(GameMapperItem).where(*due_filters)
                    .order_by(GameMapperItem.category,GameMapperItem.checked_at.is_not(None),
                        cast(GameMapperItem.quanta,Float)/GameMapperItem.weight,
                        GameMapperItem.weight.desc(),
                        GameMapperItem.next_at,GameMapperItem.key).limit(1))
                if item:
                    runner.payload={**runner.payload,'current':item.key}
                has_deep_due=await db.scalar(select(GameMapperItem.key).where(
                    GameMapperItem.kind=='game',GameMapperItem.category==4,GameMapperItem.next_at<=now(),GameMapperItem.weight>0).limit(1)) is not None
                await db.commit()
            scan_stage=None
            try:
                with work_context(Priority.AUTOMATIC,'automatic',replace=True):
                    if runner.payload.get('releases_due','')<=now().isoformat():
                        scan_stage='releases_due'
                        await self.seed_releases(runner)
                    elif (not item or item.category>=3) and runner.payload.get('highlights_due','')<=now().isoformat():
                        scan_stage='highlights_due'
                        await self.seed_browse(runner,highlights=True)
                    elif (not item or item.category==4) and not has_deep_due and runner.payload.get('browse_due','')<=now().isoformat():
                        scan_stage='browse_due'
                        await self.seed_browse(runner)
                    elif item:
                        deadline=await (self.game(item) if item.kind=='game' else self.contributor(item))
                        async with self.sessions() as db:
                            stored=await db.get(GameMapperItem,item.key)
                            stored.next_at=max(now()+timedelta(milliseconds=25),deadline)
                            stored.checked_at=now();stored.error=None
                            stored.quanta+=1
                            if deadline>now()+timedelta(minutes=1):stored.processed+=1
                            await db.commit()
                    else:return seeded
                return True
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():raise
                # Provider admission yielded; the canonical cursor/lease was
                # released by its owner. No attempts/negative evidence change.
                if scan_stage:
                    async with self.sessions() as db:
                        stored=await db.get(GameMapperState,1)
                        stored.payload={**stored.payload,scan_stage:(now()+timedelta(seconds=1)).isoformat()}
                        await db.commit()
                elif item:
                    async with self.sessions() as db:
                        stored=await db.get(GameMapperItem,item.key);stored.next_at=now()+timedelta(seconds=1)
                        await db.commit()
                return False
            except Exception as error:
                code = getattr(error, 'code', None) or 'retry_pending'
                retry_after = getattr(error, 'retry_after', 0) or 0
                escalated = False
                async with self.sessions() as db:
                    if scan_stage:
                        _, delay = _forbidden_retry_state(None, code, retry_after)
                        stored=await db.get(GameMapperState,1)
                        stored.payload={**stored.payload,scan_stage:(now()+timedelta(seconds=delay)).isoformat()}
                    elif item:
                        stored=await db.get(GameMapperItem,item.key)
                        next_error, delay = _forbidden_retry_state(stored.error, code, retry_after)
                        escalated = next_error.endswith(':backoff')
                        stored.error=next_error
                        stored.next_at=now()+timedelta(seconds=delay)
                    await db.commit()
                self._consecutive_provider_errors = getattr(self, '_consecutive_provider_errors', 0) + 1
                if code in _FORBIDDEN_CODES:
                    cooldown = min(3600, 300 * (2 ** min(4, self._consecutive_provider_errors - 1)))
                    self._provider_cooldown_until = time.monotonic() + cooldown
                elif code == 'rate_limited':
                    cooldown = max(60, retry_after or 60)
                    self._provider_cooldown_until = time.monotonic() + cooldown
                if escalated:
                    log.info('Automatic game mapping backed off entry %s (%s: %s)', item.key if item else scan_stage, type(error).__name__, code)
                else:
                    log.warning('Automatic game mapping will retry (%s: %s)', type(error).__name__, code)
                return False
            finally:
                async with self.sessions() as db:
                    runner=await db.get(GameMapperState,1)
                    runner.lease_token=runner.lease_until=None
                    runner.payload={**runner.payload,'current':None}
                    await db.commit()

    async def close(self):
        try:
            await self.discovery.source.close()
        finally:
            if self.lock_engine is not None:
                await self.lock_engine.dispose()


async def summary(db):
    runner=await state(db)
    rows=(await db.execute(select(GameMapperItem.kind,GameMapperItem.category,
        func.count().label('total'),func.count().filter(GameMapperItem.weight>0,
            or_(GameMapperItem.next_at<=now(),GameMapperItem.error.is_not(None),GameMapperItem.processed==0)).label('queued'),
        func.sum(GameMapperItem.processed).label('processed'),func.count().filter(GameMapperItem.processed>0).label('checked'),
        func.count().filter(GameMapperItem.error.is_not(None)).label('retries'))
        .group_by(GameMapperItem.kind,GameMapperItem.category))).all()
    games={str(category):sum(row.queued for row in rows if row.kind=='game' and row.category==category) for category in CLASSES}
    active=bool(runner.lease_until and runner.lease_until>now())
    current=runner.payload.get('current') if active else None
    current_name=None
    if current:
        kind,_,native=current.partition(':')
        namespace={'game':'igdb.game','person':'imdb.person','studio':'igdb.company'}.get(kind)
        if namespace:
            current_name=await db.scalar(select(CatalogueEntity.name).join(CatalogueIdentity,
                CatalogueIdentity.entity_id==CatalogueEntity.id).where(
                    CatalogueIdentity.namespace==namespace,CatalogueIdentity.external_id==native).limit(1))
    available = settings.game_background_mapper_enabled and not is_local('igdb')
    enabled = runner.enabled if available else False
    return {'enabled':enabled,'available':available,
        'state':'disabled' if not available else 'stopped' if not enabled else 'running' if active else 'idle',
        'heartbeat':runner.heartbeat.isoformat()+'Z' if runner.heartbeat else None,
        'current':current,'current_name':current_name,
        'queued_games':sum(games.values()),'categories':games,
        'people':sum(row.total for row in rows if row.kind=='person'),
        'studios':sum(row.total for row in rows if row.kind=='studio'),
        'processed':sum(row.processed or 0 for row in rows),
        'processed_games':sum(row.checked for row in rows if row.kind=='game'),
        'retries':sum(row.retries for row in rows)}


async def scheduler():
    global _wake
    from db import AsyncSessionLocal
    from core.worker_signals import TopicWaiter, event_for
    service=GameBackground(AsyncSessionLocal)
    waiter=TopicWaiter('game_background')
    _wake=event_for('game_background')
    try:
        while True:
            waiter.clear()
            if not settings.game_background_mapper_enabled:
                await waiter.wait(300)
                continue
            cooldown_remaining = getattr(service, '_provider_cooldown_until', 0.0) - time.monotonic()
            if cooldown_remaining > 0:
                await asyncio.sleep(cooldown_remaining)
                continue
            try:
                async with AsyncSessionLocal() as db:
                    runner=await state(db)
                    enabled=bool(runner.enabled)
                    local = is_local('igdb')
                    if local:
                        await db.commit()
                if not enabled and not local:
                    await waiter.wait(60)
                    continue
                worked=await service.tick()
            except asyncio.CancelledError:raise
            except Exception:
                log.exception('Automatic game runner will retry')
                worked=False
            if worked:
                service._consecutive_provider_errors = 0
                service._provider_cooldown_until = 0.0
                await asyncio.sleep(0.5)
            else:
                failures = getattr(service, '_consecutive_provider_errors', 0)
                backoff = min(3600, 30 * (2 ** min(7, failures))) if failures > 0 else 120
                await waiter.wait(backoff)
    finally:
        _wake=None
        await service.close()
