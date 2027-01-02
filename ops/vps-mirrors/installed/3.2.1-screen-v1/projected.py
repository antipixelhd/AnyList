"""Generate typed, content-addressed receipts for already-published TMDB observations."""
import asyncio,hashlib,json,sys
from datetime import timezone
from sqlalchemy import text
from db import engine

def digest(data):
    return hashlib.sha256(json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

async def main():
    request=json.load(sys.stdin)
    fields=set(request['allow'])
    ids=request['ids']
    if not ids or len(ids)>200000:
        raise ValueError('invalid batch')
    async with engine.connect() as conn:
        for i in range(0,len(ids),1000):
            async with conn.begin():
                await conn.execute(text('SET TRANSACTION READ ONLY'))
                if await conn.scalar(text('select current_database()'))!='anylist_preview_beta':
                    raise RuntimeError('wrong database')
                await conn.execute(text("SET LOCAL statement_timeout='25s'"))
                result=await conn.stream(text("""
                    WITH wanted AS (SELECT * FROM unnest(CAST(:kinds AS text[]),CAST(:ids AS text[])) AS w(kind,native))
                    SELECT s.kind,s.external_id,s.fetched_at,s.payload
                    FROM wanted w JOIN catalogue_metadata_snapshots s
                      ON s.provider='tmdb' AND s.kind=w.kind AND s.external_id=w.native
                    JOIN catalogue_identities i ON i.namespace='tmdb.'||s.kind
                      AND i.external_id=s.external_id AND i.entity_id=s.entity_id
                    WHERE s.kind IN ('movie','series') AND s.coverage->>'mirror_projection'='true'
                      AND s.coverage->>'mirror_projection_digest' IS NOT NULL AND s.error_code IS NULL
                      AND s.lease_token IS NULL AND s.expires_at>timezone('UTC',now())
                      AND s.fetched_at>timezone('UTC',now())-interval '6 months'
                """),dict(kinds=[k for k,n in ids[i:i+1000]],ids=[str(n) for k,n in ids[i:i+1000]]))
                async for kind,native,observed,data in result:
                    if not isinstance(data,dict) or data.get('id')!=int(native):
                        continue
                    content=digest({k:v for k,v in data.items() if k in fields})
                    print(kind,native,observed.replace(tzinfo=timezone.utc).timestamp(),content)
            sys.stdout.flush()
            await asyncio.sleep(.1)
    await engine.dispose()

asyncio.run(main())
