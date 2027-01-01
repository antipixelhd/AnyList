from worker import *
with closing(sqlite3.connect(WORK.as_uri()+'?mode=ro',uri=True)) as db:
    receipts=db.execute("select kind,native,state from tvdb_result where state not in ('updated','renewed','replay')").fetchall()
    print('outcomes',db.execute('select state,count(*) from tvdb_result group by 1').fetchall(),flush=True)
script=(ROOT/'publish.py').read_text().split('async def apply')[0]+"""
# The beta catalogue may have a broader previously verified TMDB payload.
# Update these fields only where already held and returned in this same response.
EXTRA={'budget','homepage','imdb_id','revenue','softcore','tagline','video',
   'created_by','in_production','languages','number_of_episodes','number_of_seasons','type'}
def selected(data):
    return {k:v for k,v in data.items() if k not in EXTRA}
def fingerprint(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

from collections import Counter
async def check():
    stats=Counter()
    async with AsyncSessionLocal() as db:
        async with db.begin():
            await db.execute(text('SET TRANSACTION READ ONLY'))
            assert await db.scalar(text('select current_database()'))=='anylist_preview_beta'
            for k,n,state in json.load(sys.stdin):
                tv=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='tvdb',MetadataSnapshot.kind==k,MetadataSnapshot.external_id==str(n)))
                ids=(await db.execute(select(CatalogueIdentity.namespace,CatalogueIdentity.external_id).where(
                    CatalogueIdentity.entity_id==tv.entity_id,CatalogueIdentity.namespace.in_(['tvdb.'+k,'tmdb.'+k,'imdb.title'])))).all()
                tid=[v for ns,v in ids if ns=='tmdb.'+k]
                reverse='unbound'
                if len(tid)==1:
                    tm=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='tmdb',MetadataSnapshot.kind==k,MetadataSnapshot.external_id==tid[0],MetadataSnapshot.entity_id==tv.entity_id))
                    reverse='no_snapshot'
                    if tm:
                        evidence=(tm.payload.get('external_ids') or {}).get('tvdb_id')
                        reverse='consistent' if str(evidence)==str(n) else ('absent' if not evidence else 'contradiction')
                        if tm.coverage.get('mirror_projection_digest')!=fingerprint(selected(tm.payload)):reverse+='-digest'
                        if not tm.expires_at or tm.expires_at<=datetime.now(timezone.utc).replace(tzinfo=None):reverse+='-expired'
                        if tm.lease_token or tm.error_code or not (tm.coverage or {}).get('mirror_projection'):reverse+='-unverified'
                stats[state,k,len(tid),sum(ns=='tvdb.'+k for ns,v in ids),sum(ns=='imdb.title' for ns,v in ids),len(refs(tv.payload,'TheMovieDB.com')),reverse]+=1
    print('hold kind tmdb_ids tvdb_ids imdb_ids previous_links reverse_evidence count')
    for key,v in sorted(stats.items()):print(*key,v)
    await engine.dispose()
asyncio.run(check())
"""
command=cmd('publish.py')
command[-1]=script
subprocess.run(command,text=True,input=json.dumps(receipts),check=True)
