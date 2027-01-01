"""Run under the existing beta service identity. Read headers before any TOASTed facts."""
import asyncio
from datetime import timezone
import json
import sys
from sqlalchemy import text
from db import engine


async def run():
    known = {}
    for line in sys.stdin:
        kind, native, stamp = line.split()
        known[kind, native] = float(stamp)
    async with engine.begin() as conn:
        await conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
        if await conn.scalar(text('select current_database()')) != 'anylist_preview_beta':
            raise RuntimeError('wrong database')
        result = await conn.stream(text("""
            SELECT id,kind,external_id,fetched_at,pg_column_size(payload)
            FROM catalogue_metadata_snapshots WHERE provider='tmdb' AND kind IN ('movie','series')
              AND fetched_at>timezone('UTC', now())-INTERVAL '6 months'
        """))
        missing = []
        due = budget = 0
        scanned = 0
        async for ident,kind,native,stamp,size in result:
            scanned += 1
            if not native.isdecimal():
                raise ValueError('Invalid snapshot identity')
            if known.get((kind,native),0) < stamp.replace(tzinfo=timezone.utc).timestamp():
                due += 1
                if len(missing)<4000 and budget < 18*1024*1024:
                    missing.append(ident)
                    budget += size or 0
        print(json.dumps(dict(scanned=scanned, due=due, expected=len(missing), stored_bytes=budget)),flush=True)
        for start in range(0,min(len(missing),4000),200):
            result = await conn.execute(text("""
                SELECT kind,external_id,fetched_at,payload::text
                FROM catalogue_metadata_snapshots WHERE id=ANY(:ids)
            """), dict(ids=missing[start:start+200]))
            for kind,native,stamp,facts in result:
                print(kind,native,stamp.replace(tzinfo=timezone.utc).isoformat(),facts,sep='\t')
    await engine.dispose()

asyncio.run(run())
