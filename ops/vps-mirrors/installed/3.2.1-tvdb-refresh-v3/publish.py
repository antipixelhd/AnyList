"""Publish only a fresh, complete, same-identity TheTVDB observation."""
import sys,json,hashlib,asyncio
from datetime import datetime,timezone
from sqlalchemy import select,text
from core.catalogue import IdentityConflict,ingest_document,write_lock
from core.catalogue_normalize import normalize_tvdb
from models.catalogue import MetadataSnapshot,CatalogueIdentity
from db import AsyncSessionLocal,engine
def digest(raw):
    return hashlib.sha256(json.dumps(raw,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
def refs(raw,name):
    return {str(r['id']).strip() for r in raw.get('remoteIds') or [] if r.get('sourceName')==name and r.get('id')}
def validate(old,new,bound,reverse=False):
    if not isinstance(new.get('name'),str) or not new['name'].strip():return 'partial'
    for k in ('genres','characters','remoteIds'):
        if not isinstance(new.get(k),list) or not all(isinstance(v,dict) for v in new[k]):return 'partial'
    if not isinstance(new.get('companies'),(dict,list)):return 'partial'
    if any(not isinstance(v.get('id'),int) for v in new['genres']):return 'partial'
    if any(old.get(k) and not new.get(k) for k in ('characters','genres','seasons','episodes','companies')):return 'coverage_review'
    if old.get('lastUpdated') and (new.get('lastUpdated') or '')<old['lastUpdated']:return 'older_source'
    for source,namespace in [('TheMovieDB.com','tmdb'),('IMDB','imdb')]:
        before,after=refs(old,source),refs(new,source)
        if len(after)>1 or len(bound[namespace])>1:return 'ambiguous'
        if before-after:return 'link_review'
        if after and bound[namespace] and after!=bound[namespace]:return 'conflict'
        if not after and bound[namespace] and namespace=='tmdb' and not reverse:return 'reverse_pending'
    return None
def attributes(raw):
    return sorted(g['id'] for g in raw.get('genres') or [] if isinstance(g,dict) and type(g.get('id'))==int)
# The beta catalogue may have a broader previously verified TMDB payload.
# Update these fields only where already held and returned in this same response.
EXTRA={'budget','homepage','imdb_id','revenue','softcore','tagline','video',
   'created_by','in_production','languages','number_of_episodes','number_of_seasons','type'}
def selected(data):
    return {k:v for k,v in data.items() if k not in EXTRA}
def fingerprint(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

async def confirms(db,snapshot,item,bound):
    expected=item.get('witness')
    if not expected or snapshot.kind!='series' or bound['tmdb']!={expected[0]}:return False
    native,stamp,receipt=expected
    tm=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='tmdb',
        MetadataSnapshot.kind=='series',MetadataSnapshot.external_id==native,MetadataSnapshot.entity_id==snapshot.entity_id,
        MetadataSnapshot.expires_at>text("timezone('UTC',now())"),
        MetadataSnapshot.fetched_at>text("timezone('UTC',now())-interval '6 months'"),
        MetadataSnapshot.fetched_at<=text("timezone('UTC',now())")).with_for_update(read=True,nowait=True))
    if not tm or tm.lease_token or tm.error_code or not (tm.coverage or {}).get('mirror_projection'):return False
    raw=tm.payload
    if not isinstance(raw,dict) or str(raw.get('id'))!=native or not isinstance(raw.get('external_ids'),dict):return False
    if raw['external_ids'].get('tvdb_id')!=item['native']:return False
    imdb=raw['external_ids'].get('imdb_id')
    claims=bound['imdb']|refs(item['raw'],'IMDB')
    if imdb and claims and claims!={str(imdb)}:return False
    return tm.fetched_at.replace(tzinfo=timezone.utc).timestamp()==stamp and fingerprint(selected(raw))==receipt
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

async def apply(session,item):
    k,n,raw=item['kind'],item['native'],item['raw']
    if k not in ('movie','series') or type(n)!=int or n!=raw.get('id') or digest(raw)!=item['digest']:raise ValueError('bad source')
    stamp=datetime.fromtimestamp(item['stamp']/1000,timezone.utc).replace(tzinfo=None)
    if stamp>datetime.now(timezone.utc).replace(tzinfo=None):raise ValueError('future receipt')
    async with session.begin() as db:
        await db.execute(text("SET LOCAL lock_timeout='800ms'"))
        await db.execute(text("SET LOCAL statement_timeout='10s'"))
        await write_lock(db)
        snapshot=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='tvdb',
            MetadataSnapshot.kind==k,MetadataSnapshot.external_id==str(n)).with_for_update())
        if not snapshot or not (snapshot.coverage or {}).get('mirror_projection') or not snapshot.fetched_at:return ['missing']
        if snapshot.lease_token or snapshot.error_code:return ['leased']
        prior=snapshot.fetched_at.replace(tzinfo=timezone.utc).timestamp()
        if snapshot.fetched_at>stamp:return ['newer']
        old=snapshot.payload
        if not isinstance(old,dict) or old.get('id')!=n:return ['binding']
        ids=(await db.execute(select(CatalogueIdentity.namespace,CatalogueIdentity.external_id).where(
            CatalogueIdentity.entity_id==snapshot.entity_id,CatalogueIdentity.namespace.in_(['tvdb.'+k,'tmdb.'+k,'imdb.title'])))).all()
        if ('tvdb.'+k,str(n)) not in ids:return ['binding']
        if snapshot.fetched_at==stamp:
            return ['replay'] if old==raw and snapshot.coverage.get('mirror_projection_digest')==item['digest'] else ['collision']
        if abs(prior-item['prior'])>.0001:return ['superseded']
        bound={'tmdb':{v for ns,v in ids if ns=='tmdb.'+k},'imdb':{v for ns,v in ids if ns=='imdb.title'}}
        order=None
        if k=='series' and n in GROUPS:
            order=official_order(n,raw)
            if not order or not same_group(n,ids):return ['ambiguous']
            bound={'tmdb':{str(GROUPS[n]['forward'])},'imdb':{GROUPS[n]['imdb']}}
        if sum(ns=='tvdb.'+k for ns,v in ids)!=1 or any(len(v)>1 for v in bound.values()):return ['ambiguous']
        reverse=await confirms(db,snapshot,item,bound) if not refs(raw,'TheMovieDB.com') else False
        hold=validate(old,raw,bound,reverse)
        if hold:return [hold]
        changes=['reverse_verified'] if reverse else []
        if old!=raw:
            doc=normalize_tvdb(raw,k)
            if order:
                total=sum(x['episodes'] for x in order['seasons'] if x['number']>0)
                doc['work']['attributes'].update(episode_count=total,regular_episode_count=total)
                # The normal merge ranks title-level TMDB ahead of TVDB. Correct only the two
                # proven season totals where ownership still belongs to these providers.
                from models.catalogue import CatalogueEntity
                parent=await db.get(CatalogueEntity,snapshot.entity_id)
                attrs,sources=dict(parent.attributes),dict(parent.field_sources)
                for field in ('episode_count','regular_episode_count'):
                    label='attributes.'+field
                    if label not in parent.protected_fields and sources.get(label) in ('tmdb','tvdb'):
                        attrs[field]=total
                        sources[label]='tvdb'
                parent.attributes,parent.field_sources=attrs,sources
            entity=await ingest_document(db,doc,'tvdb')
            if entity.id!=snapshot.entity_id:raise IdentityConflict('wrong entity')
            if attributes(old)!=attributes(raw):changes.append('genres')
            if old.get('characters')!=raw.get('characters') or old.get('companies')!=raw.get('companies'):changes.append('credits')
            if refs(old,'TheMovieDB.com')!=refs(raw,'TheMovieDB.com'):changes.append('link')
            snapshot.payload=raw
            snapshot.coverage={**doc.get('coverage',{}),'mirror_projection_digest':item['digest'],'mirror_projection':True,'extended':True}
        else:
            snapshot.coverage={**snapshot.coverage,'mirror_projection_digest':item['digest']}
        if order:snapshot.coverage={**snapshot.coverage,'reviewed_order':order}
        snapshot.fetched_at=stamp
        return ['updated' if old!=raw else 'renewed',*changes]
async def main():
    async with engine.connect() as conn:
        if await conn.scalar(text('select current_database()'))!='anylist_preview_beta':raise ValueError('wrong database')
    for line in sys.stdin:
        item=json.loads(line)
        try:result=await apply(AsyncSessionLocal,item)
        except IdentityConflict:result=['conflict']
        except Exception as exc:result=[type(exc).__name__]
        print(json.dumps(result),flush=True)
    await engine.dispose()
if __name__=='__main__':asyncio.run(main())
