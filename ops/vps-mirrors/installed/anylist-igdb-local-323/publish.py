"""Existing IGDB root observations only. No game creation, mapper or provider clients."""
import json,sqlite3,time,asyncio,sys,fcntl
from pathlib import Path
from collections import Counter
from contextlib import closing
from datetime import timezone
from sqlalchemy import select,text
from core.catalogue import merge_fields,write_lock
from models.catalogue import CatalogueEntity,CatalogueIdentity,MetadataSnapshot
from db import AsyncSessionLocal,engine
ROOT='mirror_igdb_root'
SCALARS={'name':'name','summary':'description','slug':'attributes.igdb_slug',
         'rating_count':'attributes.rating_count','hypes':'attributes.hypes','total_rating':'attributes.total_rating'}
def changed(old,new,clocks,baseline,now):
    out={}
    for key in SCALARS:
        stamp=clocks.get(key,0)
        if not baseline<stamp<=now or key not in new:continue
        value=new[key]
        if key in ('name','summary','slug'):
            if not isinstance(value,str) or not value.strip():continue
        elif key=='total_rating':
            if type(value) not in (float,int) or not 0<=value<=100:continue
        elif type(value)!=int or not 0<=value<2**63:continue
        out[key]=(stamp,old.get(key),value)
    return out
def patch(entity,receipt,fields,fetched):
    clocks=dict((receipt.coverage or {}).get('webhook_fields') or {})
    oldclocks=clocks.copy()
    stats=Counter()
    values={'attributes':{}}
    protected=set(entity.protected_fields or [])
    sources=entity.field_sources or {}
    for key,(stamp,baseline,value) in fields.items():
        dest=SCALARS[key]
        if stamp<=max(clocks.get(key,0),fetched):
            stats['older_or_equal']+=1
            continue
        if dest in protected or sources.get(dest) not in ('igdb',None):
            stats['protected']+=1
            continue
        attr=dest.startswith('attributes.')
        column=dest.split('.')[-1]
        previous=(entity.attributes or {}).get(column) if attr else getattr(entity,column)
        if previous==value:
            if key in clocks:clocks[key]=stamp
            continue
        if previous is not None and (not sources.get(dest) or key not in clocks and previous!=baseline):
            stats['different_prior']+=1
            continue
        if attr:values['attributes'][column]=value
        else:values[column]=value
        clocks[key]=stamp
        stats[key]+=1
    if values['attributes'] or len(values)>1:
        merge_fields(entity,values,'igdb')
        stats['written']+=1
    if clocks!=oldclocks:
        receipt.coverage={**(receipt.coverage or {}),'webhook_fields':clocks}
    if not stats['written']:stats['no_change']+=1
    return stats
async def apply(session,items,deferred=None):
    stats=Counter()
    if not items:return stats
    keys=list(items)
    async with session.begin() as db:
        await db.execute(text("SET LOCAL lock_timeout='800ms'"))
        await db.execute(text("SET LOCAL statement_timeout='10s'"))
        await write_lock(db)
        rows=(await db.execute(select(CatalogueIdentity.external_id,CatalogueEntity,MetadataSnapshot)
            .select_from(CatalogueIdentity).join(CatalogueEntity,CatalogueEntity.id==CatalogueIdentity.entity_id)
            .join(MetadataSnapshot,(MetadataSnapshot.entity_id==CatalogueEntity.id)&(MetadataSnapshot.external_id==CatalogueIdentity.external_id))
            .where(CatalogueIdentity.namespace=='igdb.game',CatalogueIdentity.external_id.in_(keys),
                   CatalogueEntity.kind=='game',MetadataSnapshot.provider=='igdb',MetadataSnapshot.kind==ROOT)
            .order_by(CatalogueEntity.id).with_for_update(of=(CatalogueEntity,MetadataSnapshot)))).all()
        live={s.external_id:s for s in await db.scalars(select(MetadataSnapshot).where(
            MetadataSnapshot.external_id.in_(keys),MetadataSnapshot.provider=='igdb',MetadataSnapshot.kind=='game'))}
        stats['unverified_root']+=len(keys)-len(rows)
        for k,entity,receipt in rows:
            signature,fields=items[k]
            if str((entity.attributes or {}).get('igdb_id'))!=k or not signature or (receipt.payload or {}).get('digest')!=signature:
                stats['different_root']+=1
                continue
            current=live.get(k)
            if current and (current.lease_token or current.entity_id!=entity.id):
                if deferred is not None:deferred.add(int(k))
                stats['active_or_rebound']+=1
                continue
            fetched=current.fetched_at.replace(tzinfo=timezone.utc).timestamp() if current and current.fetched_at else 0
            stats.update(patch(entity,receipt,fields,fetched))
    return stats
def gather(db,limit):
    jobs=db.execute("""SELECT o.native,o.revision,o.data,o.stamp FROM observation o
        LEFT JOIN scalar_receipt s ON s.native=o.native
        WHERE o.endpoint='games' AND o.scope='eligible' AND o.blocked=0
        AND (s.revision IS NULL OR s.revision<o.revision)
        ORDER BY o.revision LIMIT ?""",(limit,)).fetchall()
    result={}
    tally=Counter()
    stamps=[]
    for n,r,data,stamp in jobs:
        blockers=db.execute("""SELECT reason FROM unresolved WHERE endpoint='games' AND native=?
            AND reason NOT IN ('verify_membership','verify_cover','omitted_fields') LIMIT 1""",(n,)).fetchone()
        baseline=db.execute('SELECT digest,revision,facts FROM baseline.games WHERE id=?',(n,)).fetchone()
        if blockers or not baseline:
            tally['held']+=1
        else:
            signature,prior,facts=baseline
            old=json.loads(facts)
            clocks=dict(db.execute("SELECT field,stamp FROM field_time WHERE endpoint='games' AND native=?",(n,)))
            fields=changed(old,json.loads(data),clocks,prior,min(stamp,int(time.time())))
            if fields and old.get('id')==n:
                result[str(n)]=signature,fields
            else:tally['no_evidence']+=1
        stamps.append((n,r))
    return result,stamps,tally
def commit(db,stamps):
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.executemany("""INSERT OR REPLACE INTO scalar_receipt SELECT native,revision,unixepoch()
         FROM observation WHERE endpoint='games' AND native=? AND revision=?""",stamps)
async def run(limit):
    from edges import HOME,MIRROR,INDEX,signature
    if not 1<=limit<=2048:raise ValueError('batch size')
    start=time.monotonic()
    stats=Counter()
    with (HOME/'scalar.lock').open('a') as lock,closing(sqlite3.connect((HOME/'receipts.db').as_uri()+'?mode=rw',uri=True,timeout=5)) as db:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        db.execute('PRAGMA synchronous=FULL')
        db.execute('CREATE TABLE IF NOT EXISTS scalar_receipt(native INTEGER PRIMARY KEY,revision INTEGER,checked INTEGER)')
        db.execute('ATTACH ? as baseline',(MIRROR.as_uri()+'?mode=ro',))
        db.execute('ATTACH ? as rev',(INDEX.as_uri()+'?mode=ro',))
        if db.execute('SELECT signature FROM rev.info').fetchone()!=(signature(MIRROR),):raise ValueError('baseline changed')
        async with engine.connect() as conn:
            if await conn.scalar(text('select current_database()'))!='anylist_preview_beta':raise ValueError('wrong database')
        for offset in range(0,limit,32):
            with db:
                db.execute('BEGIN')
                items,stamps,totals=gather(db,min(32,limit-offset))
            if not stamps:break
            stats.update(totals)
            deferred=set()
            res=await apply(AsyncSessionLocal,items,deferred)
            stats.update(res)
            stamps=[s for s in stamps if s[0] not in deferred]
            if not stamps:break
            commit(db,stamps)
            stats['processed']+=len(stamps)
            await asyncio.sleep(.075)
    print(json.dumps(dict(stats=stats,seconds=round(time.monotonic()-start,3))))
    await engine.dispose()
if __name__=='__main__':asyncio.run(run(int(sys.argv[1])))
