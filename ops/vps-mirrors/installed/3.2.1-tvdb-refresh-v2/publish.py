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
        if sum(ns=='tvdb.'+k for ns,v in ids)!=1 or any(len(v)>1 for v in bound.values()):return ['ambiguous']
        reverse=await confirms(db,snapshot,item,bound) if not refs(raw,'TheMovieDB.com') else False
        hold=validate(old,raw,bound,reverse)
        if hold:return [hold]
        changes=['reverse_verified'] if reverse else []
        if old!=raw:
            doc=normalize_tvdb(raw,k)
            entity=await ingest_document(db,doc,'tvdb')
            if entity.id!=snapshot.entity_id:raise IdentityConflict('wrong entity')
            if attributes(old)!=attributes(raw):changes.append('genres')
            if old.get('characters')!=raw.get('characters') or old.get('companies')!=raw.get('companies'):changes.append('credits')
            if refs(old,'TheMovieDB.com')!=refs(raw,'TheMovieDB.com'):changes.append('link')
            snapshot.payload=raw
            snapshot.coverage={**doc.get('coverage',{}),'mirror_projection_digest':item['digest'],'mirror_projection':True,'extended':True}
        else:
            snapshot.coverage={**snapshot.coverage,'mirror_projection_digest':item['digest']}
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
