from worker import *
script="""
import asyncio
from sqlalchemy import text
from db import engine
async def inspect():
    async with engine.begin() as db:
        await db.execute(text('SET TRANSACTION READ ONLY'))
        assert await db.scalar(text('select current_database()'))=='anylist_preview_beta'
        await db.execute(text("SET LOCAL statement_timeout='5s'"))
        for q in ["select namespace, count(*), count(*) filter(where payload ? 'career'),sum(pg_column_size(payload)) from read_model_documents where namespace in ('screen_contributor','screen_studio') group by 1",
         "select namespace, count(*) filter(where identity like 'tmdb:%'),count(*) filter(where identity ~ '^[0-9]+$'),count(*) filter(where identity like '%:%') from read_model_documents where namespace in ('screen_contributor','screen_studio') and payload ? 'career' group by 1",
         "select count(*), count(*) filter(where (payload->'career'->'references'->'titles') is not null) from read_model_documents where namespace in ('screen_contributor','screen_studio') and variant='credits' and schema_version=1"]:
            print((await db.execute(text(q))).all())
    await engine.dispose()
asyncio.run(inspect())
"""
command=cmd('publish.py')
command[-1]=script
subprocess.run(command,check=True)
