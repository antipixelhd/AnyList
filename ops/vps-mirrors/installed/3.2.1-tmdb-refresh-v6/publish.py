# The beta catalogue may have a broader previously verified TMDB payload.
# Update these fields only where already held and returned in this same response.
EXTRA={'budget','homepage','imdb_id','revenue','softcore','tagline','video',
   'created_by','in_production','languages','number_of_episodes','number_of_seasons','type'}
def selected(data):
    return {k:v for k,v in data.items() if k not in EXTRA}
"""Beta publication through the standard catalogue transaction."""
import asyncio,hashlib,json,sys
from datetime import datetime,timezone
from sqlalchemy import select,text
from core.catalogue import IdentityConflict,ingest_document,write_lock
from core.catalogue_normalize import normalize_tmdb
from models.catalogue import MetadataSnapshot,CatalogueIdentity,CatalogueEntity
from db import AsyncSessionLocal,engine

def fingerprint(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

async def disputed(db,work,kind,native,raw):
    # A complete credit list may replace only one unambiguous work's credits.
    tm,tv='tmdb.'+kind,'tvdb.'+kind
    external=raw.get('external_ids') or {}
    claims={tm:native,'imdb.title':external.get('imdb_id') or raw.get('imdb_id')}
    if kind=='series':claims[tv]=external.get('tvdb_id')
    rows=await db.execute(select(CatalogueIdentity.namespace,CatalogueIdentity.external_id,CatalogueEntity.kind).join(
        CatalogueEntity, CatalogueEntity.id==CatalogueIdentity.entity_id).where(
        CatalogueIdentity.entity_id==work,CatalogueIdentity.namespace.in_([tm,tv,'imdb.title'])))
    seen={}
    for ns,val,owner_kind in rows:
        # IMDb can identify a movie and a series separately. A cross-kind
        # collision must not prevent the typed TMDB identity from publishing.
        if ns=='imdb.title' and owner_kind!=kind:
            continue
        if ns in seen and seen[ns]!=val:return True
        if claims.get(ns) and str(claims[ns])!=val:return True
        seen[ns]=val
    return False

# Owner-reviewed groupings. Keys are original series IDs, never episode equivalences.
GROUPS={
 428752:dict(primary=217361,forward=217361,imdb='tt29769049',seasons={0:(2036531,1),1:(2036532,12),2:(2187169,13),3:(2208344,4)},
    sources={217361:('tt29769049',None,{339132:(0,None),322136:(1,1)}),
             291753:('tt37050013',428752,{456991:(1,2)})}),
 253182:dict(primary=130728,forward=55326,imdb='tt4563516',seasons={0:(550683,12),1:(477372,13),2:(515710,12)},
    sources={55326:('tt13550618',None,{57165:(1,0)}),
             130728:('tt4563516',253182,{205022:(1,1),205025:(2,2)})})}
ROOTS={native:n for n,g in GROUPS.items() for native in g['sources']}

def same_group(n,ids):
    g=GROUPS[n]
    expected={('tvdb.series',str(n))}|{('tmdb.series',str(v)) for v in g['sources']}|{('imdb.title',v[0]) for v in g['sources'].values()}
    return set(ids)==expected

def source_scope(n,raw):
    g=GROUPS[n]
    native=raw.get('id')
    if native not in g['sources']:return None
    imdb,tvdb,parts=g['sources'][native]
    ext=raw.get('external_ids') or {}
    if ext.get('imdb_id')!=imdb or 'tvdb_id' not in ext or ext['tvdb_id']!=tvdb:return None
    if raw.get('imdb_id') and raw['imdb_id']!=imdb:return None
    rows=raw.get('seasons') or []
    if len(rows)!=len(parts) or {r['id']:r['season_number'] for r in rows}!={k:p[0] for k,p in parts.items()}:return None
    return dict(tvdb_series=n,tmdb_series=native,episode_matches_verified=False,
        seasons=[dict(tmdb_season=key,tvdb_season=g['seasons'][target][0],number=target)
                 for key,(_,target) in parts.items() if target is not None],
        unassigned=[key for key,(_,target) in parts.items() if target is None])

def official_order(n,raw):
    g=GROUPS[n]
    if raw.get('id')!=n:return None
    links=raw.get('remoteIds') or []
    for source,expected in [('IMDB',g['imdb']),('TheMovieDB.com',str(g['forward']))]:
        if {str(r.get('id')) for r in links if r.get('sourceName')==source}!={expected}:return None
    seasons=[r for r in raw.get('seasons') or [] if (r.get('type') or {}).get('id')==1]
    if len(seasons)!=len(g['seasons']) or any(r.get('seriesId')!=n for r in seasons):return None
    if {r['number']:r['id'] for r in seasons}!={num:pair[0] for num,pair in g['seasons'].items()}:return None
    eps=raw.get('episodes') or []
    if any(e.get('seriesId')!=n or type(e.get('id'))!=int or e['id']<=0 for e in eps):return None
    if len({e['id'] for e in eps})!=len(eps):return None
    positions={(s,i) for s,(_,total) in g['seasons'].items() for i in range(1,total+1)}
    if len(eps)!=len(positions) or {(e.get('seasonNumber'),e.get('number')) for e in eps}!=positions:return None
    return dict(tvdb_series=n,primary_tmdb=g['primary'],episode_matches_verified=False,
        seasons=[dict(number=num,tvdb_season=sid,episodes=count) for num,(sid,count) in g['seasons'].items()])

async def checked_scope(db,work,raw):
    n=ROOTS[raw['id']]
    ids=(await db.execute(select(CatalogueIdentity.namespace,CatalogueIdentity.external_id).where(
        CatalogueIdentity.entity_id==work,CatalogueIdentity.namespace.in_(['tvdb.series','tmdb.series','imdb.title'])))).all()
    if not same_group(n,ids):return None
    tv=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.entity_id==work,
        MetadataSnapshot.provider=='tvdb',MetadataSnapshot.kind=='series',MetadataSnapshot.external_id==str(n)))
    if not tv or tv.error_code or tv.lease_token or not tv.coverage.get('mirror_projection'):return None
    order=official_order(n,tv.payload)
    if not order or order!=tv.coverage.get('reviewed_order'):return None
    return source_scope(n,raw)

def scope_credits(doc,scope):
    # Source-level attribution only. Preserve partial and sibling credits including shared companies.
    native=scope['tmdb_series']
    primary=GROUPS[scope['tvdb_series']]['primary']==native
    doc['coverage'].update(credits_complete=False,reviewed_scope=scope)
    doc['relationships']=[]
    doc['work']['attributes']={k:v for k,v in doc['work']['attributes'].items()
        if primary and k not in ('episode_count','regular_episode_count')}
    if not primary:
        for field in ('name','description','image_url'):doc['work'].pop(field,None)
    for c in doc['credits']:
        if str(c['source_key']).startswith(('production_companies:','networks:','created_by:')):continue
        c.setdefault('attributes',{})['tmdb_series_scope']=native

async def apply(session,item):
    kind,native,raw=item['kind'],str(item['native']),item['raw']
    observed=datetime.fromtimestamp(item['observed'],timezone.utc).replace(tzinfo=None)
    observed=observed.replace(microsecond=observed.microsecond//1000*1000)
    expires=datetime.fromtimestamp(item['expires'],timezone.utc).replace(tzinfo=None)
    now=datetime.now(timezone.utc).replace(tzinfo=None)
    if kind not in ('movie','series') or str(raw.get('id'))!=native or fingerprint(selected(raw))!=item['digest'] or not observed<=now<expires:
        raise ValueError('bad observation')
    reviewed=kind=='series' and int(native) in ROOTS
    if item['prior']=='new':
        if reviewed:return 'conflict'
        if raw.get('adult') is not False or kind=='movie' and raw.get('video') is not False:return 'excluded'
        if not (raw.get('popularity',0)>=1 or raw.get('vote_count',0)>=250):return 'outside'
        async with session.begin() as db:
            await db.execute(text("SET LOCAL lock_timeout='800ms'"))
            await db.execute(text("SET LOCAL statement_timeout='10s'"))
            await write_lock(db)
            snapshot=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='tmdb',
                MetadataSnapshot.kind==kind,MetadataSnapshot.external_id==native).with_for_update())
            if snapshot:
                if (snapshot.fetched_at==observed and snapshot.payload==raw and not snapshot.lease_token
                    and snapshot.coverage.get('mirror_projection_digest')==item['digest'] and snapshot.entity_id
                    and snapshot.entity_id==await db.scalar(select(CatalogueIdentity.entity_id).where(
                    CatalogueIdentity.namespace=='tmdb.'+kind,CatalogueIdentity.external_id==native))):return 'replay'
                return 'existing'
            doc=normalize_tmdb(raw,kind)
            for identity in doc['work']['identities']:
                match=await db.scalar(select(CatalogueIdentity.entity_id).where(CatalogueIdentity.namespace==identity['namespace'],
                     CatalogueIdentity.external_id==str(identity['external_id'])))
                if match is not None and await disputed(db,match,kind,native,raw):return 'conflict'
            entity=await ingest_document(db,doc,'tmdb')
            db.add(MetadataSnapshot(provider='tmdb',kind=kind,external_id=native,entity_id=entity.id,
                fetched_at=observed,expires_at=expires,payload=raw,coverage={**doc['coverage'],
                'mirror_projection_digest':item['digest'],'mirror_projection':True}))
            return 'admitted'
    async with session.begin() as db:
        await db.execute(text("SET LOCAL lock_timeout='750ms'"))
        await db.execute(text("SET LOCAL statement_timeout='10s'"))
        await write_lock(db)
        snapshot=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='tmdb',
            MetadataSnapshot.kind==kind,MetadataSnapshot.external_id==native).with_for_update())
        if not snapshot or not (snapshot.coverage or {}).get('mirror_projection'):
            return 'unverified'
        if snapshot.lease_token or snapshot.error_code:return 'leased'
        work=await db.scalar(select(CatalogueIdentity.entity_id).where(
            CatalogueIdentity.namespace=='tmdb.'+kind,CatalogueIdentity.external_id==native))
        if not work or snapshot.entity_id!=work:return 'binding'
        scope=None
        if reviewed:
            scope=await checked_scope(db,work,raw)
            if not scope or source_scope(ROOTS[int(native)],snapshot.payload)!=scope:return 'conflict'
        elif await disputed(db,work,kind,native,raw):return 'conflict'
        if snapshot.fetched_at>observed:return 'newer'
        previous=snapshot.payload
        old=fingerprint(selected(previous))
        raw={k:v for k,v in raw.items() if k not in EXTRA or k in previous}
        if snapshot.fetched_at==observed:
            return 'replay' if raw==previous else 'collision'
        if old!=item['prior']:return 'diverged'
        if 'prior_observed' in item and abs(snapshot.fetched_at.replace(tzinfo=timezone.utc).timestamp()-item['prior_observed'])>.0001:return 'diverged'
        if set(previous)-set(raw):return 'narrower'
        for key in ('tvdb_id','imdb_id'):
            before=(previous.get('external_ids') or {}).get(key)
            after=raw['external_ids'].get(key)
            if before and before!=after:return 'link_review'
        if previous.get('genres') and not raw.get('genres'):return 'category_review'
        changed=raw!=previous or bool(scope and snapshot.coverage.get("reviewed_scope")!=scope)
        if changed:
            doc=normalize_tmdb(raw,kind)
            if scope:
                scope_credits(doc,scope)
                from models.catalogue import CatalogueCredit
                keys={str(c['source_key'])[:200] for c in doc['credits'] if 'tmdb_series_scope' in c.get('attributes',{})}
                sibling=await db.scalar(select(CatalogueCredit.id).where(CatalogueCredit.work_id==work,
                    CatalogueCredit.provider=='tmdb',CatalogueCredit.source_key.in_(keys),
                    CatalogueCredit.attributes['tmdb_series_scope'].astext!=native).limit(1))
                if sibling:return 'conflict'
            entity=await ingest_document(db,doc,'tmdb')
            if entity.id!=work:raise IdentityConflict('binding changed')
            snapshot.payload=raw
            snapshot.coverage={**doc['coverage'],'mirror_projection_digest':item['digest'],'mirror_projection':True}
        snapshot.fetched_at=observed
        snapshot.expires_at=expires
        return 'updated' if changed else 'renewed'
async def main():
    async with engine.connect() as conn:
        if await conn.scalar(text('select current_database()'))!='anylist_preview_beta':raise ValueError('wrong deployment')
    for line in sys.stdin:
        item=json.loads(line)
        try:
            outcome=await apply(AsyncSessionLocal,item)
        except IdentityConflict:outcome='conflict'
        except Exception as exc:outcome=type(exc).__name__
        print(json.dumps(outcome),flush=True)
    await engine.dispose()
if __name__=='__main__':asyncio.run(main())
