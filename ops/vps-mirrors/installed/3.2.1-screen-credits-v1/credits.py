"""Revalidate materialized shared screen credits against local sources only."""
import asyncio,json,sys,time
from collections import Counter
from sqlalchemy import text
from core import read_models as models,contributor_career as career,contributor_read_model as inputs
from db import AsyncSessionLocal,engine
PAGE=text("""SELECT namespace,identity,payload ? 'career',revision
 FROM read_model_documents
 WHERE namespace IN ('screen_contributor','screen_studio') AND schema_version=1 AND variant='credits'
 AND (namespace,identity)>(:ns,:ident) ORDER BY namespace,identity LIMIT :take""")
def route(key):
    ident=key.identity
    if key.namespace=='screen_studio':
        entity,_,native=ident.partition(':')
        if not entity.isdecimal():return None
        if int(entity):return 'studio','catalogue:'+entity
        root=native.split('|')[0]
        if root.isdecimal() and int(root):return 'studio','tmdb:'+root
    elif key.namespace=='screen_contributor':
        if ident.isdecimal():return 'person','catalogue:'+ident
        if ident.startswith('tmdb:') and ident[5:].isdecimal():return 'person',ident
    return None

async def refresh(db,key,full,revision,apply):
    target=route(key)
    if not target:return 'unsupported'
    kind,path=target
    if not full:
        saved=await models.read_document(db,key)
        if not saved or saved.revision!=revision:return 'raced'
        if not saved.stale:return 'current'
        if not apply:return 'due'
        if kind!='person' or not key.identity.isdecimal():return 'unsupported'
        person=int(key.identity)
        # Recheck the version under the row lock before writing a credit-only payload.
        locked=await db.scalar(text("""SELECT revision FROM read_model_documents
            WHERE namespace=:namespace AND identity=:identity AND variant=:variant AND schema_version=:schema_version
              AND NOT (payload ? 'career') FOR UPDATE SKIP LOCKED"""),vars(key))
        if locked!=revision:return 'raced'
        await inputs.local_credit_facts(db,inputs.person_member_ids(person),person_id=person)
        await db.commit()
        return 'refreshed' if await models.read_document(db,key,allow_stale=False) else 'pending'
    resolved,prepared,observed=await career.read(db,kind,path,None,role=None)
    if not resolved:return 'unresolved'
    entity,native,_=resolved
    ref=entity.id if entity else None
    if career.document_key(kind,ref,native)!=key:return 'rebound'
    if prepared is not None:return 'current'
    if not apply:return 'due'
    if native and not observed:return 'missing_evidence'
    if not await career.build(db,kind,ref,native):return 'pending'
    resolved,prepared,_=await career.read(db,kind,path,None,role=None)
    if not resolved or prepared is None:return 'pending'
    owner,native,_=resolved
    return 'refreshed' if career.document_key(kind,owner.id if owner else None,native)==key else 'rebound'

async def run(factory,cursor,apply,limit=24):
    start=time.monotonic()
    stats=Counter()
    async with factory() as db:
        rows=(await db.execute(PAGE,dict(ns=cursor[0],ident=cursor[1],take=limit+1))).all()
    if not inputs.enabled():return dict(cursor=cursor,stats={'disabled':1})
    n=0
    for ns,ident,full,revision in rows[:limit]:
        if n and (time.monotonic()-start>12 or stats['refreshed']>=6):break
        key=models.DocumentKey(ns,ident,'credits',1)
        async with factory() as db:
            stats[await refresh(db,key,full,revision,apply)]+=1
        cursor=[ns,ident]
        n+=1
        await asyncio.sleep(.035)
    return dict(cursor=cursor if n<len(rows) else ['', ''],stats=dict(stats),seconds=round(time.monotonic()-start,3))

async def main():
    request=json.load(sys.stdin)
    async with engine.connect() as conn:
        if await conn.scalar(text('select current_database()'))!='anylist_preview_beta':raise ValueError('wrong database')
    print(json.dumps(await run(AsyncSessionLocal,request['cursor'],request['apply'])))
    await engine.dispose()
if __name__=='__main__':asyncio.run(main())
