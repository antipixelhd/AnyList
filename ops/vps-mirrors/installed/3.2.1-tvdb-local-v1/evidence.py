"""Read only the affected beta identities and source facts. Never call upstream."""
import asyncio,sys,json
from sqlalchemy import text
from db import AsyncSessionLocal,engine
from core.series_changes import _known_tvdb_episodes

SQL=text("""
WITH wanted AS (SELECT * FROM unnest(CAST(:kinds AS text[]),CAST(:ids AS text[])) k(kind,native))
SELECT w.kind,w.native,v.entity_id IS NOT NULL,
  CASE WHEN s.entity_id=v.entity_id AND s.error_code IS NULL AND s.lease_token IS NULL
    AND (s.expires_at IS NULL OR s.expires_at>timezone('UTC',now()))
    AND s.payload->>'id'=w.native AND s.coverage->>'mirror_projection'='true'
    THEN EXTRACT(EPOCH FROM s.fetched_at)::double precision END AS observed,
  s.payload->'remoteIds',s.payload->'genres',
  ARRAY(SELECT other.external_id FROM catalogue_identities other WHERE other.entity_id=v.entity_id
    AND other.namespace='tmdb.'||w.kind ORDER BY other.external_id)
FROM wanted w
LEFT JOIN catalogue_identities v ON v.namespace='tvdb.'||w.kind AND v.external_id=w.native
LEFT JOIN catalogue_metadata_snapshots s ON s.provider='tvdb' AND s.kind=w.kind AND s.external_id=w.native
""")
async def main():
    request=json.load(sys.stdin)
    async with AsyncSessionLocal() as db:
        async with db.begin():
            await db.execute(text('SET TRANSACTION READ ONLY'))
            if await db.scalar(text('SELECT current_database()'))!='anylist_preview_beta':raise ValueError('beta required')
            await db.execute(text("SET LOCAL statement_timeout='15s'"))
            episodes=request['episode']
            if len(episodes)>15000:raise ValueError('episode limit')
            for i in range(0,len(episodes),1000):
                parents=await _known_tvdb_episodes(db,episodes[i:i+1000])
                for child,parent in parents.items():
                    if parent:print(json.dumps(['episode',child,parent]))
        titles=request['title']
        if len(titles)>8000:raise ValueError('title limit')
        for start in range(0,len(titles),200):
            batch=titles[start:start+200]
            async with db.begin():
                await db.execute(text('SET TRANSACTION READ ONLY'))
                await db.execute(text("SET LOCAL statement_timeout='15s'"))
                result=await db.execute(SQL,dict(kinds=[k for k,n in batch],ids=[str(n) for k,n in batch]))
                for kind,native,bound,stamp,remote,genres,links in result:
                    tmdb=None
                    if stamp and isinstance(remote,list) and all(isinstance(r,dict) for r in remote):
                        tmdb=[str(r.get('id')) for r in remote if r.get('sourceName')=='TheMovieDB.com']
                    categories=None
                    if stamp and isinstance(genres,list) and all(isinstance(r,dict) and type(r.get('id'))==int for r in genres):
                        categories=sorted({r['id'] for r in genres})
                    print(json.dumps([kind,int(native),bound,stamp,tmdb,categories,links]))
            await asyncio.sleep(.05)
    await engine.dispose()
if __name__=='__main__':asyncio.run(main())
