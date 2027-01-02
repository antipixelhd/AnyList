from admit import *
from core.game_children import eligible_children
async def inspect():
    with closing(sqlite3.connect((HOME/'receipts.db').as_uri()+'?mode=ro',uri=True)) as c:
        print('flags',list(c.execute('select reason,count(*),count(distinct native) from unresolved group by reason')))
        print('groups',list(c.execute('select endpoint,count(*) from unresolved group by endpoint')))
        print('sizes',list(c.execute("select name,sum(pgsize) from dbstat group by name order by 2 desc limit 10")))
        print('rows',[(k,c.execute('select count(*) from '+k).fetchone()[0]) for k in ('observation','impact','work','source_change','fan')])
        print('holds',[(g,d['name'],d.get('parent_game')) for g,a in c.execute("select native,data from observation join unresolved using(endpoint,native) where reason='new_game_hold'") if (d:=json.loads(a)) and candidate(c,g)[0]=='candidate' and d.get('parent_game')])
    async with AsyncSessionLocal() as db,db.begin():
        await db.execute(text('SET TRANSACTION READ ONLY'))
        assert await db.scalar(text('select current_database()'))=='anylist_preview_beta'
        print('credit_jobs',await db.scalar(select(text('count(*)')).select_from(S).where(S.kind=='game_credit_job',S.entity_id.in_(select(S.entity_id).where(S.kind==KIND)))))
        print('scalars',await db.scalar(select(text('count(*)')).select_from(S).where(S.provider=='igdb',S.kind=='mirror_igdb_root',S.coverage.has_key('webhook_fields'))))
        counts=Counter()
        for s in await db.scalars(select(S).where(S.provider=='igdb',S.kind==KIND)):
            ident=await catalogue.resolve_identity(db,'igdb.game',s.external_id)
            assert ident.entity_id==s.entity_id
            e=await db.get(E,s.entity_id)
            assert e.name and str(e.attributes['igdb_id'])==s.external_id
            k=e.attributes['game_class']
            if k=='game':assert e.image_url
            else:
                parent=await catalogue.resolve_identity(db,'igdb.game',str(s.payload['parent']))
                sub=eligible_children(parent.entity_id,public=True)
                assert await db.scalar(select(sub.c.id).where(sub.c.id==e.id))==e.id
            counts[k]+=1
        print('verified',counts)
    await engine.dispose()
asyncio.run(inspect())
