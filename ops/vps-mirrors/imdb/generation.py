"""Private beta generation watcher. Provider generations are the only admission clock."""
import argparse,asyncio,fcntl,gzip,json,os,sqlite3,time,resource
from collections import Counter,defaultdict
from contextlib import asynccontextmanager,closing
from pathlib import Path
from datetime import timedelta
from sqlalchemy import select,text
from core import game_imdb_local_mirror as m
from db import AsyncSessionLocal,engine
G,R=m.GameMappingGeneration,m.GameMappingReference
S,I,E=m.MetadataSnapshot,m.CatalogueIdentity,m.CatalogueEntity
ROOT=Path('/var/lib/anylist-imdb-generation')
MIRROR=Path('/var/lib/anylist-mirror/shared/igdb-capture.sqlite3')
OVERLAY=Path('/var/lib/anylist-igdb-inbox/receipts.db')
# Last published full IMDb-first run and its complete Wikidata generation, checked at deployment.
BASE={'imdb':'9e792a07f86b46a0a67a1299650cf7b2','wikidata':'57d7879e062b46a0a67a1299650cf7b2'}
BASE['wikidata']='57d7879e062b4124a0d0b195331f2cb9'
OVERLAY_NON_BLOCKING=('verify_membership','verify_cover','omitted_fields','unknown_eligibility')

class IncompleteWikidataScope(RuntimeError):
    pass

def changes(old,new):
    titles={k for k in old['imdb'].keys()|new['imdb'].keys() if old['imdb'].get(k)!=new['imdb'].get(k)}
    for k in old['wikidata'].keys()|new['wikidata'].keys():
        a,b=old['wikidata'].get(k),new['wikidata'].get(k)
        if a!=b:
            for row in (a,b):
                if row:titles.update(row[1])
    return titles
async def active(db):
    result={}
    for gen in await db.scalars(select(G).where(G.active.is_(True),G.source.in_(('imdb','wikidata')))):
        scope=gen.coverage.get('scope')
        if gen.source=='wikidata' and scope not in ('complete_wikidata_dump','complete_wikidata_game_links'):
            raise IncompleteWikidataScope(f'incomplete Wikidata scope: {scope!r}')
        if (gen.source in result or not gen.published_at or gen.coverage.get('complete') is not True
            or not m.now()-timedelta(days=2 if gen.source=='imdb' else 7)<=gen.observed_at<=m.now()+timedelta(minutes=5)):
            raise RuntimeError('missing or stale generation')
        result[gen.source]=gen.id
    if len(result)!=2:raise RuntimeError('missing active generation')
    return result
async def index(db,ids):
    output={}
    for provider,key in ids.items():
        fields=[R.native,R.data['fingerprint'].astext,R.imdb_ids]
        q=select(*fields).where(R.generation==key)
        if provider=='imdb':
            q=q.where(R.native.startswith('tt')).add_columns(m.func.md5(R.data['value']['akas'].astext))
        rows={}
        async for row in await db.stream(q):
            if not row[1]:raise RuntimeError('missing fingerprint')
            rows[row[0]]=[row[1],sorted(row[2] or []),*row[3:]]
        if not rows:raise RuntimeError('empty generation')
        output[provider]=rows
    return output
def save(path,data):
    tmp=path.with_suffix('.next')
    with tmp.open('wb') as f:
        f.write(gzip.compress(json.dumps(data,separators=(',',':')).encode(),compresslevel=2))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp,path)
def load(path):
    return json.loads(gzip.decompress(path.read_bytes()))
def approved(path):
    if path == MIRROR:
        from edges import INDEX,signature
        with closing(sqlite3.connect(INDEX.as_uri()+'?mode=ro',uri=True)) as db:
            if db.execute('select signature from info').fetchone()!=(signature(path),):
                raise RuntimeError('unverified IGDB baseline')
    return [path.stat().st_size,path.stat().st_mtime_ns]

def _tables(db):
    return {r[0] for r in db.execute("select name from sqlite_master where type='table'")}

def pending_overlay_ids(overlay_path):
    if not overlay_path or not Path(overlay_path).exists():
        return set()
    pending=set()
    with closing(sqlite3.connect(Path(overlay_path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        t=_tables(db)
        for tbl in ('work','source_change'):
            if tbl in t:
                pending.update(r[0] for r in db.execute(f"select native from {tbl} where endpoint='games'"))
        if 'observation' in t:
            pending.update(r[0] for r in db.execute("select native from observation where endpoint='games' and blocked=1"))
        if 'unresolved' in t:
            placeholders=','.join('?' for _ in OVERLAY_NON_BLOCKING)
            pending.update(r[0] for r in db.execute(
                f"select native from unresolved where endpoint='games' and reason not in ({placeholders})",
                OVERLAY_NON_BLOCKING))
        if 'impact' in t:
            if 'impact_receipt' in t:
                pending.update(r[0] for r in db.execute("""select i.game from impact i
                    left join impact_receipt r on r.game=i.game
                    where r.epoch is null or r.epoch<i.epoch"""))
            else:
                pending.update(r[0] for r in db.execute('select game from impact'))
    return pending

def available_roots(path,roots,overlay_path=None):
    # Settled overlay-only admitted games reach future daily IMDb-first generations;
    # in-flight, blocked, or unresolved games stay excluded until settled.
    before=approved(path)
    ov=overlay_path if overlay_path is not None else (OVERLAY if path==MIRROR else None)
    overlay_revs={}
    if ov and Path(ov).exists():
        for gid in pending_overlay_ids(ov):
            roots.pop(str(gid),None)
        with closing(sqlite3.connect(Path(ov).resolve().as_uri()+'?mode=ro',uri=True)) as db:
            if 'observation' in _tables(db):
                overlay_revs={str(gid):rev for gid,rev in db.execute(
                    "select native,revision from observation where endpoint='games' and blocked=0 and scope='eligible'")
                    if str(gid) in roots}
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        base_revs={str(gid):rev for gid,rev in db.execute('select id,revision from games') if str(gid) in roots}
    result={}
    for gid,rev in base_revs.items():
        if gid in overlay_revs:
            result[gid]=[roots[gid],rev,overlay_revs[gid]]
        else:
            result[gid]=[roots[gid],rev]
    for gid,rev in overlay_revs.items():
        if gid not in result:
            result[gid]=[roots[gid],0,rev]
    if approved(path)!=before:raise RuntimeError('mirror changed during read')
    return result,before

def merge_overlay(mirror,overlay_path):
    """Overlay settled eligible IGDB games and verified former titles into LocalIGDBMirror."""
    if not overlay_path or not Path(overlay_path).exists():
        return 0
    pending=pending_overlay_ids(overlay_path)
    added=0
    with closing(sqlite3.connect(Path(overlay_path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        t=_tables(db)
        if 'observation' not in t:
            return 0
        former=defaultdict(list)
        if 'former_name' in t:
            for gid,name in db.execute('select native,name from former_name order by stamp,name'):
                former[gid].append({'name':name})
        alts=defaultdict(list)
        for raw_alt, in db.execute("select data from observation where endpoint='alternative_names' and blocked=0"):
            obj=json.loads(raw_alt)
            if isinstance(obj.get('game'),int) and isinstance(obj.get('name'),str) and obj['name'].strip():
                alts[obj['game']].append({'name':obj['name'].strip()})
        for gid,raw_str in db.execute("select native,data from observation where endpoint='games' and blocked=0 and scope='eligible'"):
            if gid in pending:
                continue
            d=json.loads(raw_str)
            merged=dict(mirror.games.get(gid,{'id':gid}))
            merged['id']=gid
            for k in ('name','slug','first_release_date','themes'):
                if k in d:merged[k]=d[k]
            if 'game_type' in d:
                merged['game_type']={'id':d['game_type']} if isinstance(d['game_type'],int) else d['game_type']
            if 'platforms' in d:
                merged['platforms']=[{'id':p} if isinstance(p,int) else p for p in d['platforms']]
            if 'parent_game' in d:
                merged['parent_game']={'id':d['parent_game']} if isinstance(d['parent_game'],int) else d['parent_game']
            if 'version_parent' in d:
                merged['version_parent']={'id':d['version_parent']} if isinstance(d['version_parent'],int) else d['version_parent']
            combined_alts=[*(merged.get('alternative_names') or []),*alts.get(gid,[]),*former.get(gid,[])]
            if combined_alts:
                merged['alternative_names']=combined_alts
            compact=m._compact_igdb(merged)
            mirror.games[gid]=compact
            if key:=m._spacing_key(compact.get('name')):
                if gid not in mirror.by_spacing.get(key,()):
                    mirror.by_spacing.setdefault(key,[]).append(gid)
            for name in m._igdb_names(compact):
                sp=m.spelling(name)
                if sp:mirror.by_spelling.setdefault(sp,set()).add(gid)
                for fmt in m.title_formats(name):
                    mirror.by_format.setdefault(fmt,set()).add(gid)
            added+=1
    return added

async def plan(factory,state,base=BASE,path=MIRROR,overlay_path=None):
    async with factory() as db,db.begin():
        await db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
        ids=await active(db)
        if state and state['ids']==ids and 'roots' in state:return None
        old=state['index'] if state else await index(db,base)
        current=await index(db,ids)
        prior=state.get('roots',{}) if state else {}
        daily=not state or state['ids']['imdb']!=ids['imdb']
        roots,signature=prior,approved(path)
        if daily or 'roots' not in state:
            records=await db.stream(select(I.external_id,I.entity_id).join(E,E.id==I.entity_id)
                .where(I.namespace=='igdb.game',E.kind=='game'))
            roots,signature=await asyncio.to_thread(available_roots,path,{g:w async for g,w in records},overlay_path)
        arrivals=sorted(int(g) for g,v in roots.items() if v!=prior.get(g)) if state and 'roots' in state else []
        deferred=state.get('deferred',[]) if state else []
        pending=changes(old,current)
        if daily:pending.update(deferred)
        return dict(ids=ids,index=current,pending=sorted(pending),roots=roots,arrivals=arrivals,
                    signature=signature,deferred=[] if daily else deferred)
def impacted(gids,overlay_path=OVERLAY):
    if not gids:return set()
    if len(gids)!=1:
        return set(gids) & pending_overlay_ids(overlay_path)
    # Recheck the candidate immediately before publication without scanning
    # every outstanding dependency for each individual game.
    gid=next(iter(gids))
    if not overlay_path or not Path(overlay_path).exists():
        raise RuntimeError('missing live IGDB inbox')
    with closing(sqlite3.connect(Path(overlay_path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        placeholders=','.join('?' for _ in OVERLAY_NON_BLOCKING)
        pending=db.execute(f"""select
            exists(select 1 from work where endpoint='games' and native=?)
            or exists(select 1 from source_change where endpoint='games' and native=?)
            or exists(select 1 from observation where endpoint='games' and native=? and blocked=1)
            or exists(select 1 from unresolved where endpoint='games' and native=? and reason not in ({placeholders}))
            or exists(select 1 from impact i left join impact_receipt r on r.game=i.game
                      where i.game=? and (r.epoch is null or r.epoch<i.epoch))""",
            (gid,gid,gid,gid,*OVERLAY_NON_BLOCKING,gid)).fetchone()[0]
        return {gid} if pending else set()
async def evaluate(factory,path,plan,stats,overlay_path=None):
    refs=m.LocalReferenceIndex()
    await refs.load(factory)
    if not refs.wiki_is_complete or plan['ids']!={'imdb':refs.imdb_generation,'wikidata':refs.wiki_generation}:raise RuntimeError('changed references')
    mirror=m.LocalIGDBMirror(path)
    stats['mirror']=await asyncio.to_thread(mirror.load)
    ov=overlay_path if overlay_path is not None else (OVERLAY if path==MIRROR else None)
    if ov and Path(ov).exists():
        stats['overlay_games']=await asyncio.to_thread(merge_overlay,mirror,ov)
    if not stats['mirror'] or approved(path)!=plan['signature']:raise RuntimeError('baseline changed')
    slugs={r['slug']:gid for gid,r in mirror.games.items() if r.get('slug')}
    async with factory() as db:
        claimed=await m._claimed_titles(db)
    selected=set(plan['pending'])
    decisions={}
    targets=set()
    for tid in sorted(selected):
        if tid not in refs.imdb_by_id:stats['absent']+=1;continue
        if tid in claimed:stats['owned']+=1;continue
        action,info=m._evaluate_imdb_title(tid,refs.imdb_by_id[tid],mirror,refs,slugs)
        stats[action]+=1
        decisions[tid]=(action,info)
        if action=='bind':targets.add(info['igdb_id'])
    # An unchanged, unclaimed IMDb title can block a changed proposal. Never
    # depend on batch boundaries or publish that competitor as a side effect.
    conflicts=set()
    arrivals=set(plan['arrivals'])
    if targets or arrivals:
        owners={}
        for i,(tid,title) in enumerate(refs.imdb_by_id.items()):
            if tid in claimed:continue
            action,info=decisions[tid] if tid in decisions else m._evaluate_imdb_title(tid,title,mirror,refs,slugs)
            if arrivals.intersection(candidates(action,info)) and tid not in selected:
                decisions[tid]=(action,info)
                stats['late_proposals']+=1
            if action=='bind' and (info['igdb_id'] in targets or info['igdb_id'] in arrivals):
                g=info['igdb_id']
                if g in owners:conflicts.add(g)
                owners[g]=tid
            if i%500==0:await asyncio.sleep(.02)
    stats['collisions']=len(conflicts)
    return refs,mirror,decisions,conflicts
async def execute(factory,state_path,mirror_path,apply,base=BASE,overlay_path=None):
    start=time.monotonic()
    stats=Counter()
    state=load(state_path) if state_path.exists() else None
    work=await plan(factory,state,base,mirror_path,overlay_path=overlay_path)
    del state
    if work is None:return {'idle':1}
    stats['changed']=len(work['pending'])
    stats['arrivals']=len(work['arrivals'])
    if work['pending'] or work['arrivals']:
        if mirror_path==MIRROR:
            available=next(int(r.split()[1]) for r in Path('/proc/meminfo').read_text().splitlines() if r.startswith('MemAvailable:'))
            if available<6*1024*1024:raise RuntimeError('defer for foreground memory')
        refs,mirror,decisions,conflicts=await evaluate(factory,mirror_path,work,stats,overlay_path=overlay_path)
        if apply:
            if approved(mirror_path)!=work['signature']:raise RuntimeError('mirror changed')
            retry=set(work['deferred'])
            ov=overlay_path if overlay_path is not None else (OVERLAY if mirror_path==MIRROR else OVERLAY)
            await publish(factory,refs,mirror,decisions,conflicts,stats,retry,overlay_path=ov)
            work['deferred']=sorted(retry)
            work['decisions']={k:[a,list(candidates(a,info))] for k,(a,info) in decisions.items()}
    async with factory() as db:
        if await active(db)!=work['ids']:raise RuntimeError('retry newer generation')
    if apply:save(state_path,work)
    return dict(**stats,seconds=round(time.monotonic()-start,2),peak_mib=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,1))
async def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--direction',choices=['imdb'],required=True)
    parser.add_argument('--reserved',action='store_true',required=True)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    if os.nice(0)<15:os.nice(15-os.nice(0))
    with (ROOT/'worker.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        async with engine.connect() as db:
            if await db.scalar(text('select current_database()'))!='anylist_preview_beta':raise RuntimeError('wrong database')
        try:
            result=await execute(AsyncSessionLocal,ROOT/'state.gz',MIRROR,args.apply)
        except IncompleteWikidataScope as exc:
            # Cache-only Wikidata generations remain excluded from reconciliation.
            result={'deferred':1,'reason':str(exc)}
        print(json.dumps(result),flush=True)
    await engine.dispose()

def candidates(action,info):
    if action=='bind':return [info['igdb_id']]
    if action=='parent':return [info['parent_igdb_id']]
    if action=='corroborate':return info.get('igdb_ids',[])
    return []

async def publish(factory,refs,mirror,decisions,conflicts,stats,retry=None,overlay_path=OVERLAY):
    if retry is None:retry=set()
    gids=set(gid for a,i in decisions.values() for gid in candidates(a,i))
    if not gids:return
    pending=impacted(gids,overlay_path) if overlay_path!=OVERLAY else impacted(gids)
    async with factory() as db:
        rows=(await db.execute(select(I.external_id,E.id,E.attributes,E.updated_at,E.created_at)
            .join(E,E.id==I.entity_id).where(I.namespace=='igdb.game',E.kind=='game',
            I.external_id.in_([str(gid) for gid in gids])))).all()
        entries={int(g):(wid,attrs,updated,created,False) for g,wid,attrs,updated,created in rows}
        excluded=await m._primary_exclusions(db,mirror,entries)
        reviewed=await m._reviewed_candidates(db,refs)
    targets=defaultdict(list)
    for tid,(action,info) in decisions.items():
        for gid in candidates(action,info):
            if gid in conflicts or gid in pending:
                if gid in pending:retry.add(tid)
                stats['held_dependency']+=1;continue
            if gid not in entries:stats['outside_catalogue']+=1;continue
            wid,attrs,*_=entries[gid]
            if wid in excluded or str(attrs.get('igdb_id') or gid)!=str(gid) or (wid,str(gid),tid) in reviewed:
                stats['excluded']+=1;continue
            if action=='bind':
                year=refs.imdb_by_id[tid].get('year')
                years=m.years(mirror.games[gid])
                if (info['source']=='wikidata' and year and years and year<min(years)) or m.predates_version(info['header'],attrs):
                    stats['version_review']+=1;continue
            targets[wid].append((gid,tid,action,info))
    for wid,items in sorted(targets.items()):
        direct=[it for it in items if it[2]=='bind']
        if len(direct)>1:stats['work_collision']+=1;continue
        choice=direct or items
        if len(choice)>1:stats['ambiguous']+=1;continue
        gid,tid,action,info=choice[0]
        if (impacted([gid],overlay_path) if overlay_path!=OVERLAY else impacted([gid])):retry.add(tid);stats['held_dependency']+=1;continue
        async with factory() as db:
            await db.execute(text("SET LOCAL lock_timeout='1200ms'"))
            await m.catalogue.write_lock(db)
            await m._check_generations(db,refs)
            ids=(await db.execute(select(I.namespace,I.external_id).where(I.entity_id==wid,
                I.namespace.in_(['igdb.game','imdb.title'])))).all()
            entity=await db.get(E,wid)
            if entity and entity.updated_at!=entries[gid][2]:retry.add(tid)
            if (not entity or entity.updated_at!=entries[gid][2] or [v for k,v in ids if k=='igdb.game']!=[str(gid)]
                or (action!='parent' and any(k=='imdb.title' for k,v in ids)) or await db.scalar(m.shared_editions(wid))):
                stats['changed_or_owned']+=1;continue
            if await db.scalar(select(I.id).where(I.namespace=='imdb.title',I.external_id==tid)) or await db.scalar(
                select(S.id).where(S.provider=='imdb',S.kind.in_([m.PARENT_KIND,'game_credit_alias']),S.external_id==tid)):
                stats['claimed']+=1;continue
            job=await db.scalar(select(S).where(S.provider=='imdb',S.kind==m.JOB,S.external_id==str(wid)).with_for_update())
            if job and (job.entity_id!=wid or job.lease_token or job.error_code=='identity_conflict' or
                job.coverage.get('mapping_revalidation') or job.coverage.get('reviewed') or job.coverage.get('access_revision') or
                tid in (job.coverage.get('reviewed_candidates') or []) or
                job.coverage.get('state') in ('conflict','excluded','mapped','complete')):
                if job.lease_token:retry.add(tid)
                stats['protected']+=1;continue
            @asynccontextmanager
            async def locked_session():
                yield db
            if action=='bind':
                await m._flush_bindings(locked_session,[(wid,info['source'],tid,info['evidence'])],stats)
            elif action=='parent':
                await m._flush_parent_participations(locked_session,[(tid,wid,info['proof'])],stats)
            elif action=='corroborate':
                retry.add(tid)
                previous=(job.payload or {}).get('imdb_candidate') if job else None
                refresh=previous and previous['id']==tid and previous['igdb_id']==str(gid) and (
                    previous['imdb_generation']!=refs.imdb_generation or previous['wiki_generation']!=refs.wiki_generation)
                if job and ((job.next_attempt_at and not refresh) or job.coverage.get('state') not in ('unmapped','unresolved')):
                    stats['corroboration_held']+=1;continue
                if not job:
                    job=S(provider='imdb',kind=m.JOB,entity_id=wid,external_id=str(wid),payload={},coverage={'state':'unresolved'})
                    db.add(job)
                job.payload={**(job.payload or {}),'imdb_candidate':{'id':tid,'igdb_id':str(gid),
                    'imdb_generation':refs.imdb_generation,'wiki_generation':refs.wiki_generation}}
                from core.game_work import demand
                stamp=m.now()
                job.next_attempt_at=max(job.next_attempt_at or stamp,stamp)
                job.coverage={**job.coverage,**m.requested_coverage(stamp)}
                await demand(db,m.job_key('imdb',m.JOB,wid),priority=m.Priority.AUTOMATIC,reset=True)
                await db.commit()
                stats['automatic']+=1
        await asyncio.sleep(.15)

if __name__=='__main__':asyncio.run(main())

