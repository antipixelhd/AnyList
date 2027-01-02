from worker import *
with closing(sqlite3.connect(WORK.as_uri()+'?mode=ro',uri=True)) as db:
    receipts=db.execute("select kind,native,stamp,digest from tvdb_result where state in ('updated','renewed','replay')").fetchall()
    if not receipts:raise ValueError('missing receipts')
    from pathlib import Path
    script=(ROOT/'publish.py').read_text().split('async def apply')[0]+"""
async def check():
    items=json.load(sys.stdin)
    matches=0
    async with AsyncSessionLocal() as db:
        async with db.begin():
            await db.execute(text('SET TRANSACTION READ ONLY'))
            assert await db.scalar(text('select current_database()'))=='anylist_preview_beta'
            for k,n,stamp,expected in items:
                record=await db.scalar(select(MetadataSnapshot).join(CatalogueIdentity,CatalogueIdentity.entity_id==MetadataSnapshot.entity_id).where(
                    MetadataSnapshot.provider=='tvdb',MetadataSnapshot.kind==k,MetadataSnapshot.external_id==str(n),
                    CatalogueIdentity.namespace=='tvdb.'+k,CatalogueIdentity.external_id==str(n)))
                if record and record.payload.get('id')==n and record.coverage.get('mirror_projection_digest')==expected and digest(record.payload)==expected and round(record.fetched_at.replace(tzinfo=timezone.utc).timestamp()*1000)==stamp:matches+=1
    print(json.dumps(dict(receipts=len(items),matched=matches)))
    await engine.dispose()
    if matches!=len(items):raise ValueError('mismatch')
asyncio.run(check())
"""
    command=cmd('publish.py')
    command[-1]=script
    subprocess.run(command,text=True,input=json.dumps(receipts),check=True)
    print('outcomes',db.execute('select state,count(*) from tvdb_result group by 1').fetchall())
    print('pending',len(plan(db,100000)), 'in transit',db.execute('select count(*) from tvdb_delivery').fetchone()[0])
