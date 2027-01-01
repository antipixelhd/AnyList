from admit import *
async def inspect():
    with closing(sqlite3.connect((HOME/'receipts.db').as_uri()+'?mode=ro',uri=True)) as c:
        unknown={str(n) for n, in c.execute("select native from observation where scope='unknown' and endpoint='games'")}
        print('unknown types',list(c.execute("select json_extract(data,'$.game_type'),count(*) from observation where scope='unknown' and endpoint='games' group by 1")))
        print('covers',list(c.execute("""select o.scope,count(*),sum(pic.blocked=0 and json_extract(pic.data,'$.game')=o.native and json_extract(pic.data,'$.image_id') is not null) from unresolved u join observation o using(endpoint,native) left join observation pic on pic.endpoint='covers' and pic.native=json_extract(o.data,'$.cover') where u.reason='verify_cover' group by 1""")))
        print('held',list(c.execute("select reason,count(*) from unresolved group by 1")))
        print('unknown has ports',c.execute("select count(*) from observation where scope='unknown' and json_array_length(data,'$.ports')>0").fetchone())
    async with AsyncSessionLocal() as db,db.begin():
        await db.execute(text('SET TRANSACTION READ ONLY'))
        assert await db.scalar(text('select current_database()'))=='anylist_preview_beta'
        print('unknown catalogue evidence',Counter((e.attributes.get('game_class'),bool(e.attributes.get('platforms'))) for e in await db.scalars(select(E).join(I,I.entity_id==E.id).where(I.namespace=='igdb.game',I.external_id.in_(unknown)))))
    await engine.dispose()
asyncio.run(inspect())
