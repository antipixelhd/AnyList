"""Publish native-safe game roots and playable children only from local evidence."""
import asyncio,sqlite3,json,time,sys,fcntl,hashlib
from collections import Counter
from contextlib import closing
from sqlalchemy import select,text
from sqlalchemy.exc import DBAPIError
from core import catalogue
from core.game_types import igdb_game_class,playable_child,mobile_only,INDEPENDENT
from core.game_content import erotic_game
from core.catalogue_normalize import normalize_igdb,document
from models.catalogue import CatalogueEntity as E,CatalogueIdentity as I,MetadataSnapshot as S,CatalogueRelationship as R
from db import AsyncSessionLocal,engine
from edges import HOME,MIRROR,INDEX,signature
from projection import value_ok
from publish_root import publish_root
from publish import patch,SCALARS
from local import dump
KIND='igdb_local_admission'
def classify(d,scope):
    k=igdb_game_class(d)
    if k in ('mod','pack','fork'):return 'outside_scope'
    if k in ('update','episode','season'):return 'dependency_only'
    if d.get('version_parent') or k in ('bundle','port'):return 'version_or_bundle'
    if scope=='excluded' or erotic_game(d):return 'excluded'
    if k not in ('game','dlc','expansion'):return 'type_review'
    if k=='game' and d.get('parent_game'):return 'parent_review'
    if not d.get('platforms'):return 'missing_platform'
    attrs={'game_class':k,'platforms':[{'id':i} for i in d['platforms']]}
    if mobile_only(attrs):return 'excluded'
    if k!='game':
        if not playable_child(attrs,d.get('name','')):return 'nonplayable'
        if not d.get('parent_game'):return 'missing_parent'
    elif scope!='eligible':return 'eligibility_review'
    if not d.get('name') or not d.get('slug') or 'themes' not in d:return 'missing_content_evidence'
    return 'candidate'

def waiting(c,kind,n):
    return any(c.execute('select 1 from '+table+' where endpoint=? and native=?',(kind,n)).fetchone() for table in ('work','source_change'))
def candidate(c,g):
    r=c.execute("select data,scope,revision,stamp,blocked,checksum from observation where endpoint='games' and native=?",(g,)).fetchone()
    if not r or r[4] or waiting(c,'games',g):return 'pending',None
    d=json.loads(r[0])
    state=classify(d,r[1])
    if state!='candidate':return state,None
    if not r[5] or not 0<r[3]<=time.time() or c.execute("select 1 from unresolved where endpoint='games' and native=? and reason not in ('new_game_hold','verify_cover','verify_membership','omitted_fields','unknown_eligibility')",(g,)).fetchone():return 'conflict',None
    raw={k:d[k] for k in ('name','slug','game_type','themes','summary','first_release_date') if k in d}
    raw.update(id=g,platforms=[{'id':i} for i in d['platforms']])
    if d.get('parent_game'):
        p=d['parent_game']
        if p==g or waiting(c,'games',p):return 'parent_review',None
        check=c.execute("select blocked,scope,data from observation where endpoint='games' and native=?",(p,)).fetchone()
        if check and (check[0] or check[1]!='eligible' or igdb_game_class(json.loads(check[2]))!='game'):return 'parent_review',None
        raw['parent_game']={'id':p}
    cover=d.get('cover')
    x=c.execute("select data,blocked,revision from observation where endpoint='covers' and native=?",(cover,)).fetchone()
    if x and not x[1] and not waiting(c,'covers',cover) and not c.execute("select 1 from unresolved where endpoint='covers' and native=?",(cover,)).fetchone():
        pic=json.loads(x[0])
        image=pic.get('image_id')
        if pic.get('game')==g and value_ok('image_id',image):
            raw['cover']={'id':cover,'url':f'https://images.igdb.com/igdb/image/upload/t_cover_big/{image}.jpg'}
    if 'cover' not in raw and 'parent_game' not in raw:return 'missing_cover',None
    clocks=dict(c.execute("select field,stamp from field_time where endpoint='games' and native=?",(g,)))
    return 'candidate',(raw,r[2],d,clocks)

async def apply(factory,c,g,item,write):
    raw,rev,d,clocks=item
    k=igdb_game_class(raw)
    native=str(g)
    async with factory() as db,db.begin():
        await db.execute(text("SET LOCAL lock_timeout='900ms'"))
        if write:await catalogue.write_lock(db)
        if candidate(c,g)!=('candidate',item):return 'superseded'
        identity=await catalogue.resolve_identity(db,'igdb.game',native)
        receipt=await db.scalar(select(S).where(S.provider=='igdb',S.kind==KIND,S.external_id==native))
        if identity:
            if not receipt or receipt.entity_id!=identity.entity_id:return 'existing_identity'
            if receipt.payload['revision']==rev:return 'settled'
        elif receipt:return 'identity_review'
        parent=None
        if k!='game':
            pid=str(d['parent_game'])
            pi=await catalogue.resolve_identity(db,'igdb.game',pid)
            parent=await db.get(E,pi.entity_id) if pi else None
            if (not parent or parent.kind!='game' or str(parent.attributes.get('igdb_id'))!=pid
                or parent.attributes.get('game_class')!='game' or parent.attributes.get('is_erotic')
                or mobile_only(parent.attributes) or erotic_game(parent.attributes) or parent.attributes.get('mobile_only') or parent.attributes.get('adult')):return 'parent_review'
        if not write:return 'ready_'+k
        if identity:
            e=await db.get(E,identity.entity_id)
            if (str(e.attributes.get('igdb_id'))!=native or e.attributes.get('game_class')!=k or
                receipt.payload.get('parent')!=d.get('parent_game')):return 'identity_review'
            live=await db.scalar(select(S).where(S.provider=='igdb',S.kind=='game',S.external_id==native))
            if live:return 'foreground_review'
            fields={a:(clocks[a],None,d[a]) for a in SCALARS if a in clocks and a in d}
            if all(stamp<=receipt.coverage.get('webhook_fields',{}).get(key,0) for key,(stamp,_,_) in fields.items()):return 'unchanged'
            changed=patch(e,receipt,fields,0)
            receipt.payload={**receipt.payload,'revision':rev}
            return 'updated' if changed['written'] else 'unchanged'
        if await db.scalar(select(S).where(S.provider=='igdb',S.kind=='game',S.external_id==native)):return 'foreground_review'
        if k=='game':
            e=await publish_root(db,raw,'new_native')
        else:
            work=normalize_igdb(raw)['work']
            e=await catalogue.ingest_document(db,document(work),'igdb')
            db.add(R(source_id=e.id,target_id=parent.id,provider='igdb',relation=k,attributes={'source_active':True}))
        if str(e.attributes.get('igdb_id'))!=native or e.attributes.get('game_class')!=k:raise ValueError('identity')
        for field in ('rating_count','hypes','total_rating'):
            if field in d:catalogue.merge_fields(e,{'attributes':{field:d[field]}},'igdb')
        db.add(S(provider='igdb',kind=KIND,external_id=native,entity_id=e.id,
            payload={'revision':rev,'parent':d.get('parent_game')},
            coverage={'webhook_fields':{a:v for a,v in clocks.items() if a in SCALARS}}))
        await db.flush()
        if candidate(c,g)!=('candidate',item):raise catalogue.IdentityConflict('newer evidence')
        return 'created_'+k
async def attempt(factory,c,g,item,write):
    try:return await apply(factory,c,g,item,write)
    except catalogue.IdentityConflict:return 'identity_review'
    except DBAPIError as ex:
        if getattr(ex.orig,'sqlstate',None)!='55P03':raise
        return 'busy'

async def run(write):
    t=time.monotonic()
    stats=Counter()
    async with engine.connect() as conn:
        if await conn.scalar(text('select current_database()'))!='anylist_preview_beta':raise ValueError('wrong database')
    with (HOME/'admission.lock').open('a') as lock,closing(sqlite3.connect((HOME/'receipts.db').as_uri()+'?mode=rw',uri=True,timeout=2)) as c:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        c.execute('pragma synchronous=FULL')
        c.execute("attach ? as baseline",(MIRROR.as_uri()+'?mode=ro',))
        c.execute("attach ? as rev",(INDEX.as_uri()+'?mode=ro',))
        if c.execute("select signature from rev.info").fetchone()!=(signature(MIRROR),):raise ValueError('invalid baseline')
        rows=c.execute("""select u.native,u.revision from unresolved u where endpoint='games' and reason='new_game_hold'
            and not exists(select 1 from baseline.games where id=u.native) order by u.revision""").fetchall()
        cursor=HOME/'admission.cursor'
        last=int(cursor.read_text()) if cursor.exists() else 0
        rows.sort(key=lambda pair:(pair[1]<=last,pair[1]))
        bookmark=None
        for g,rev in rows:
            state,item=candidate(c,g)
            if item:
                if stats['checked']>=64:stats['deferred']+=1;continue
                bookmark=rev
                state=await attempt(AsyncSessionLocal,c,g,item,write)
                stats['checked']+=1
                await asyncio.sleep(.075)
            stats[state]+=1
            if write and (state in ('outside_scope','dependency_only','excluded','nonplayable','settled','updated','unchanged') or state.startswith('created_')):
                with c:
                    c.execute("delete from unresolved where endpoint='games' and native=? and revision=? and reason='new_game_hold'",(g,rev))
                    if item and 'cover' in item[0]:
                        c.execute("delete from unresolved where endpoint='games' and native=? and revision=? and reason='verify_cover'",(g,rev))
        if write and bookmark and stats['deferred']:
            tmp=cursor.with_suffix('.next')
            tmp.write_text(str(bookmark))
            tmp.replace(cursor)
        print(json.dumps(dict(stats=stats,held_before=len(rows),mirror_changes=c.total_changes,seconds=round(time.monotonic()-t,3))))
    await engine.dispose()
if __name__=='__main__':asyncio.run(run('--apply' in sys.argv))
