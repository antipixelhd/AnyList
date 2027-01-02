from worker import *
with closing(sqlite3.connect(WORK.as_uri()+'?mode=ro',uri=True)) as db:
    items=[dict(kind=k,native=n,revision=r,raw={}) for k,n,r in db.execute("select kind,native,revision from tvdb_result where state='missing_link'")]
    for item in items:item['witness']=witness(db,item)
script=(ROOT/'publish.py').read_text().split('async def apply')[0].replace('with_for_update(read=True,nowait=True)','execution_options()')+"""
from collections import Counter
async def check():
    stats=Counter()
    async with AsyncSessionLocal() as db:
        async with db.begin():
            await db.execute(text('SET TRANSACTION READ ONLY'))
            assert await db.scalar(text('select current_database()'))=='anylist_preview_beta'
            for item in json.load(sys.stdin):
                k,n=item['kind'],item['native']
                tv=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='tvdb',MetadataSnapshot.kind==k,MetadataSnapshot.external_id==str(n)))
                ids=(await db.execute(select(CatalogueIdentity.namespace,CatalogueIdentity.external_id).where(
                    CatalogueIdentity.entity_id==tv.entity_id,CatalogueIdentity.namespace.in_(['tvdb.'+k,'tmdb.'+k,'imdb.title'])))).all()
                bound={'tmdb':{v for ns,v in ids if ns=='tmdb.'+k},'imdb':{v for ns,v in ids if ns=='imdb.title'}}
                if any(len(v)>1 for v in bound.values()):stats['ambiguous']+=1
                elif await confirms(db,tv,item,bound):stats['confirmed']+=1
                elif not item['witness']:stats['missing_receipt']+=1
                else:
                    tm=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='tmdb',MetadataSnapshot.kind==k,MetadataSnapshot.external_id==item['witness'][0]))
                    if tm.fetched_at.replace(tzinfo=timezone.utc).timestamp()!=item['witness'][1]:stats['stamp']+=1
                    elif fingerprint(selected(tm.payload))!=item['witness'][2]:stats['digest']+=1
                    else:stats['other']+=1
    print(dict(stats))
    await engine.dispose()
asyncio.run(check())
"""
command=cmd('publish.py')
command[-1]=script
subprocess.run(command,text=True,input=json.dumps(items),check=True)
