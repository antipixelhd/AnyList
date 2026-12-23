"""Ranked public game discovery pages with separately projected viewer state."""
import base64
import copy
import hashlib
import hmac
import json
import re
import time
from datetime import date, timedelta

from sqlalchemy import and_, literal, select

from core.config import settings
from core.catalogue_providers import ProviderError
from core.game_browse_sources import GameBrowseSources
from core.game_browse_policy import accepts
from core.game_release_dates import in_range
from models.catalogue import CatalogueEntity, CatalogueIdentity
from models.games import GameChildState, GameEntry

CATEGORIES = {'trending':'Trending','most_played':'Most Played','sellers':'Top sellers',
    'newest':'Newest','popular':'All-time popular','score':'Highest rated'}
PAGE_AGE = timedelta(hours=2)
RELEASE_POLICY='game-content-v3-bundles-no-mobile'


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def encode_cursor(scope, key, expires):
    body = base64.urlsafe_b64encode(json.dumps([scope,key,expires],separators=(',',':')).encode()).decode().rstrip('=')
    signature = hmac.new(settings.secret_key.encode(),body.encode(),hashlib.sha256).hexdigest()
    return body+'.'+signature


def decode_cursor(value, scope):
    try:
        if len(value)>512:
            raise ValueError()
        body,signature = value.split('.')
        expected = hmac.new(settings.secret_key.encode(),body.encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature,expected):
            raise ValueError()
        actual,key,expires = json.loads(base64.urlsafe_b64decode(body+'='*(-len(body)%4)))
        if actual!=scope or not isinstance(key,str) or not re.fullmatch(r'[0-9a-f]{64}',key):
            raise ValueError()
        if isinstance(expires,bool) or not isinstance(expires,int) or expires>time.time()+7500:
            raise ValueError()
        if expires<=time.time():
            raise ProviderError('cursor_expired')
        return key,expires
    except (ValueError,TypeError,UnicodeError):
        raise ProviderError('invalid_cursor') from None


async def filters(sources, *, category, genres='', platforms='', start=None, end=None, q='',
        min_metacritic=0, min_igdb_score=0, timeline=False, hide_erotic_games=True, status=None, today=None, policy=None, facet=None):
    if (category not in CATEGORIES or not 0<=min_metacritic<=100 or not 0<=min_igdb_score<=100
            or (min_metacritic or min_igdb_score) and category!='trending'):
        raise ProviderError('invalid_request')
    if timeline and category!='newest' or status not in (None, 'released', 'upcoming'):
        raise ProviderError('invalid_request')
    try:
        for value in (start,end,today):
            if value and (not re.fullmatch(r'\d{4}-\d{2}-\d{2}',value) or not 1900<=date.fromisoformat(value).year<=2200):
                raise ValueError()
        if start and end and start>end:
            raise ValueError()
    except ValueError:
        raise ProviderError('invalid_request') from None
    if len(genres)>1000 or len(platforms)>5000 or len(q)>100:
        raise ProviderError('invalid_request')
    if facet is None:
        facet = await sources.facets()
    genre_keys = {row['id'] for row in facet['genres']}
    chosen_genres = sorted({value for value in genres.split(',') if value})
    if not set(chosen_genres)<=genre_keys:
        raise ProviderError('invalid_request')
    chosen = {value for value in platforms.split(',') if value}
    groups = {row['id']:row for row in facet['platform_groups']}
    devices = {device['id']:group['id'] for group in groups.values() for device in group['devices']}
    if not chosen<=set(groups)|set(devices):
        raise ProviderError('invalid_request')
    identifiers = set()
    for group in groups.values():
        selected_devices = {value for value in chosen if devices.get(value)==group['id']}
        if group['id']=='pc' and 'pc' in chosen:
            identifiers.update([3,6,14])
        else:
            # Device refinements replace the broad selected console family.
            values = selected_devices or ({device['id'] for device in group['devices']} if group['id'] in chosen else set())
            identifiers.update(int(value.split(':')[1]) for value in values)
    query = {'category':category,'genres':chosen_genres,'platforms':sorted(identifiers),
        'start':start,'end':end,'q':q.strip(),'min_metacritic':min_metacritic,
        'min_igdb_score':min_igdb_score,'timeline':timeline,'hide_erotic_games':hide_erotic_games}
    if status or timeline:
        today = today or date.today().isoformat()
        if status == 'upcoming':
            query.update(start=max(start or today, today), ascending=True)
        else:
            query.update(end=min(end or today, today), released_before=today)
    if policy and not query['q']:
        query['policy'] = {**policy, **({'score': min_igdb_score} if min_igdb_score else {})}
    return query


def matches(row, query):
    from core.game_types import mobile_only
    if mobile_only(row):return False
    if query.get('hide_erotic_games',True) and row.get('is_erotic'):return False
    if query['genres'] and not set(query['genres']).intersection(g['id'] for g in row.get('genres',[])):
        return False
    if query['platforms'] and not {f'igdb.platform:{p}' for p in query['platforms']}.intersection(row.get('platform_ids',[])):
        return False
    return (accepts(row, query.get('policy', {}))
        and in_range(row,query['start'],query['end'],released_before=query.get('released_before')))


class GameBrowse:
    def __init__(self, sources=None):
        self.sources = sources or GameBrowseSources()

    async def frame(self, query, position, snapshot, *, limit=24):
        source = self.sources
        category = query['category']
        start, end = query['start'], query['end']
        if start and end and start > end:
            return {'data': {'rows': [], 'source': 'IGDB release dates'}}
        release_options = {key: query[key] for key in ('ascending', 'released_before') if key in query}
        if query['timeline'] and query['q']:
            return await source.timeline_search(snapshot=snapshot,offset=position[0],q=query['q'],
                genres=[int(value.split(':')[1]) for value in query['genres']],platforms=query['platforms'],
                start=start,end=end,**release_options)
        if query['q'] or category in {'newest','popular'}:
            return await source.catalogue_feed(category if category in {'newest','popular'} else 'popular',
                offset=position[0],genres=[int(value.split(':')[1]) for value in query['genres']],
                platforms=query['platforms'],start=start,end=end,q=query['q'],**release_options,
                **({'policy':query['policy']} if 'policy' in query else {}),
                **({'search_mode':position[1]} if query['q'] else {}))
        if category=='most_played':
            return await source.most_played(offset=position[0], snapshot=position[1] or None, preview=limit<=6)
        if category=='score':
            return await source.highest_rated(page=position[0],start=position[1])
        return await source.attention(sellers=category=='sellers',offset=position[0])

    async def page(self, query, *, limit=24, cursor=None, wait_seconds=None, prepared_rows=None,
                   prepared_total=None, prepared_loader=None):
        if not 1<=limit<=48:
            raise ProviderError('invalid_request')
        policy = RELEASE_POLICY + ('-steam-segments-v2' if query['category']=='most_played' and not query['q'] else '')
        if query['q']:
            policy += '-release-bundles-v1'
        from core.local_authority import is_local
        if is_local('igdb'):
            policy += '-local-igdb'
        scope = digest([policy,query,limit])
        previous = None
        if cursor:
            parent,expires = decode_cursor(cursor,scope)
            previous = await self.sources.cache.peek('igdb','game_browse_pages',parent,max_age=PAGE_AGE)
            if previous.get('projection')!=2:
                raise ProviderError('cursor_expired')
            if previous.get('expires')!=expires or previous.get('scope')!=scope or not previous.get('has_more'):
                raise ProviderError('invalid_cursor')
            key = digest([scope,parent])
        else:
            key = digest([2,scope,int(time.time()//7200)])
        expires = previous['expires'] if previous else int(time.time()+7200)
        def draft(rows,state):
            return dict(projection=2,scope=scope,expires=expires,rows=rows,has_more=False,
                partial=True,coverage_limited=state.get('limited',False),stale=state.get('stale',False),
                source=state.get('source'),source_at=state.get('source_at'),fetched_at=state.get('fetched_at'),
                prepared=state.get('prepared',False),verification_pending=True)
        async def load(publish=None):
            loaded_prepared = None
            initial_rows, initial_total = prepared_rows, prepared_total
            if initial_rows is None and prepared_loader and cursor is None:
                loaded_prepared = await prepared_loader(0, None)
                if loaded_prepared:
                    initial_rows = loaded_prepared['rows']
                    initial_total = loaded_prepared['total']
            state = copy.deepcopy(previous['continuation']) if previous else dict(
                position=[1,0] if query['category']=='score' and not query['q'] else [0,0],
                buffer=[row for row in (initial_rows or []) if matches(row, query)],seen=[],
                exhausted=initial_rows is not None and (initial_total is None or len(initial_rows) >= initial_total),
                prepared_offset=len(initial_rows or []), partial=False,limited=False,
                prepared_total=initial_total,
                source_at=None,source='prepared Games feed' if initial_rows is not None else None,
                prepared=initial_rows is not None,
                generation=loaded_prepared.get('generation') if loaded_prepared else None,
                stale=False,fetched_at=None,
                window=int(time.time()//7200))
            seen = set(state['seen'])
            rows,frames,examined,scores = [],0,0,{}
            published=0
            if publish:await publish(draft([],state))
            while len(rows)<limit:
                if not state['buffer']:
                    if state['exhausted'] or frames>=2:
                        break
                    if state.get('prepared') and prepared_loader:
                        loaded = await prepared_loader(state['prepared_offset'], state.get('generation'))
                        raw = loaded['rows'] if loaded else None
                        state['prepared_offset'] += len(raw or [])
                        state['exhausted'] = not raw or (state.get('prepared_total') is not None and state['prepared_offset'] >= state['prepared_total'])
                        state['buffer'] = [row for row in (raw or []) if matches(row, query)]
                        frames += 1
                        if not state['buffer']:
                            continue
                        result = None
                    else:
                        result = await self.frame(query,state['position'],state['window'],limit=limit)
                    if result is None:
                        continue
                    frames+=1
                    data = result['data']
                    observed = data.get('source_at')
                    if state['source_at'] and observed:
                        # Primitive timestamps are per-record calculations, not
                        # a formal immutable-feed version. Never mistake small
                        # calculation differences for an expired cursor.
                        state['partial'] |= state['source_at']//86400!=observed//86400
                        state['source_at']=min(state['source_at'],observed)
                    else:
                        state['source_at']=observed or state['source_at']
                    state['source']='IGDB daily Steam top sellers' if query['category']=='sellers' and not query['q'] else data['source']
                    state['fetched_at']=result.get('fetched_at')
                    state['partial'] |= bool(data.get('partial'))
                    state['limited'] |= bool(data.get('coverage_limited'))
                    state['stale'] |= bool(result.get('stale'))
                    state['buffer']=[row for row in data['rows'] if matches(row,query)]
                    state['exhausted']=not bool(data.get('has_more',False))
                    if query['category']=='score' and not query['q']:
                        state['position']=[data.get('next_page',251),data.get('next_start',0)]
                        beyond = state['position'][0]>250
                    else:
                        state['position']=[data.get('next_offset',10001),data.get('snapshot',0) if query['category']=='most_played' and not query['q'] else data.get('search_mode',0)]
                        beyond = state['position'][0]>10000
                    if beyond and not state['exhausted']:
                        state['limited']=True;state['exhausted']=True
                    if not state['buffer']:
                        continue
                if query['min_metacritic'] and examined>=48:
                    break
                if query['min_metacritic'] and state['buffer'][0]['igdb_id'] not in scores:
                    batch = state['buffer'][:min(24,48-examined)]
                    async def progress(available):
                        nonlocal published
                        prefix=list(rows);included=set(seen)
                        for candidate in batch:
                            identifier=candidate['igdb_id']
                            if identifier in included:continue
                            if identifier not in available:break
                            included.add(identifier)
                            value=available[identifier]
                            if value is not None and value>=query['min_metacritic']:
                                prefix.append({**candidate,'metacritic':value})
                                if len(prefix)>=limit:break
                        if len(prefix)>published:
                            await publish(draft(prefix,state));published=len(prefix)
                    known = await self.sources.critic_scores(batch,**({'on_progress':progress} if publish else {}))
                    scores.update({row['igdb_id']:known.get(row['igdb_id']) for row in batch})
                value = state['buffer'].pop(0)
                identifier = value['igdb_id']
                if identifier in seen:
                    continue
                seen.add(identifier);examined+=1
                if query['min_metacritic']:
                    critic = scores[identifier]
                    if critic is None:
                        state['partial']=True
                        continue
                    if critic<query['min_metacritic']:
                        continue
                    value={**value,'metacritic':critic}
                rows.append(value)
            state['seen']=sorted(seen)
            return dict(projection=2,scope=scope,expires=expires,rows=rows,continuation=state,
                has_more=bool(state['buffer']) or not state['exhausted'],partial=state['partial'] or state['limited'],
                coverage_limited=state['limited'],stale=state['stale'],prepared=state.get('prepared',False),
                source=state['source'],source_at=state['source_at'],fetched_at=state['fetched_at'])
        # A recently cached page can contain a ranking that already aged out.
        # Retry from the current published chart rather than replaying a 503.
        freshness = {}
        if not cursor and not query['q'] and query['category'] in {'trending','sellers','most_played'}:
            maximum = 86400 if query['category'] == 'most_played' else 3 * 86400
            freshness['accept'] = lambda page: not page.get('source_at') or GameBrowseSources.current_source(page, maximum)
        if wait_seconds is not None and query['min_metacritic']:
            cached=await self.sources.cache.progressive('igdb','game_browse_pages',key,load,
                ttl=PAGE_AGE,max_stale=PAGE_AGE,wait_seconds=wait_seconds,**freshness)
            public=cached['data'] or draft([],{})
            if public.get('verification_pending') and cached.get('error'):
                public={**public,'verification_pending':False,'verification_error':cached['error']}
        elif is_local('igdb') and query['q'] and not cursor and not query['min_metacritic']:
            # Local indexed text search reads fresh PostgreSQL directly (zero write
            # amplification and immediate visibility of inserts/renames/removals).
            public = await load()
            if public['has_more']:
                key = digest([2, scope, time.time_ns()])
                async def _keep():
                    return public
                await self.sources.cache.get('igdb', 'game_browse_pages', key, _keep, ttl=PAGE_AGE, max_stale=PAGE_AGE)
        else:
            public=(await self.sources.cache.get('igdb','game_browse_pages',key,load,ttl=PAGE_AGE,max_stale=PAGE_AGE,**freshness))['data']
        if public['expires']<=time.time():
            raise ProviderError('cursor_expired')
        observed = public.get('source_at')
        if observed and not public.get('prepared') and not query['q'] and query['category'] in {'trending','sellers','most_played'}:
            age = 86400 if query['category']=='most_played' else 3*86400
            if not time.time()-age<=observed<=time.time()+300:
                raise ProviderError('unavailable')
        rows = public['rows']
        if is_local('igdb') and rows:
            # Always recheck current local visibility at delivery so games marked
            # removed, adult, or mobile-only after page 1 never leak on page 2+.
            ids = [str(row['igdb_id']) for row in rows]
            async with self.sources.cache.sessions() as db:
                current_rows = (
                    await db.execute(
                        select(CatalogueIdentity.external_id, CatalogueEntity.attributes)
                        .join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
                        .where(
                            CatalogueIdentity.namespace == 'igdb.game',
                            CatalogueIdentity.external_id.in_(ids),
                            CatalogueEntity.kind == 'game',
                        )
                    )
                ).all()
            current_by_id = {ext_id: (attrs or {}) for ext_id, attrs in current_rows}
            hide_erotic = query.get('hide_erotic_games', True)
            from core.game_local_browse import _is_inactive, _is_mobile_only
            filtered_rows = []
            for row in rows:
                attrs = current_by_id.get(str(row['igdb_id']))
                if attrs is None:
                    continue
                if _is_inactive(attrs) or _is_mobile_only(attrs):
                    continue
                if hide_erotic and attrs.get('is_erotic') is True:
                    continue
                filtered_rows.append(row)
            rows = filtered_rows
        return ({name:public[name] for name in ('has_more','partial','coverage_limited','stale','source','source_at','fetched_at')} | {
            'rows': rows,
            'cursor':encode_cursor(scope,key,public['expires']) if public['has_more'] else None,
            **({'verification_pending':True,'retry_after':2} if public.get('verification_pending') else {}),
            **({'verification_error':public['verification_error']} if public.get('verification_error') else {})})


async def project(db, viewer_id, page):
    rows = page['rows']
    identifiers = [str(row['igdb_id']) for row in rows]
    query = select(CatalogueIdentity.external_id,CatalogueIdentity.entity_id).join(
        CatalogueEntity,CatalogueEntity.id==CatalogueIdentity.entity_id).where(
        CatalogueIdentity.namespace=='igdb.game',CatalogueIdentity.external_id.in_(identifiers),CatalogueEntity.kind=='game')
    if viewer_id is not None:
        query = query.add_columns(GameEntry.status,GameEntry.score,GameChildState.status,GameChildState.score).outerjoin(
            GameEntry,and_(GameEntry.work_id==CatalogueEntity.id,GameEntry.user_id==viewer_id)).outerjoin(
            GameChildState,and_(GameChildState.work_id==CatalogueEntity.id,GameChildState.user_id==viewer_id,GameChildState.base_entry_id.is_not(None)))
    else:
        query = query.add_columns(literal(None),literal(None),literal(None),literal(None))
    known = {str(row[0]):row for row in (await db.execute(query)).all()} if identifiers else {}
    cards = []
    for row in rows:
        identity = known.get(str(row['igdb_id']))
        cards.append({key:value for key,value in row.items() if key not in {
            'identity_evidence','platform_ids','is_erotic','rating_count','hypes','total_rating','ai_keywords'}} | {
            'id':identity[1] if identity else None,'list_status':(identity[2] or identity[4]) if identity else None,
            'score':(identity[3] if identity[2] else identity[5]) if identity else None})
    return {key:value for key,value in page.items() if key!='rows'} | {'results':cards}
