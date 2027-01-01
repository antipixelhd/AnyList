import sqlite3,json,time,sys,fcntl
from collections import Counter
from edges import HOME,MIRROR,INDEX,signature
from projection import compatible,ranked,value_ok
from local import dump,mark
def decide(gid,reason,data,stamp,checksum,evidence):
    events=json.loads(evidence)
    if len(events)!=1:return None
    op,obj=events[0]
    if op not in (1,2) or not obj or obj.get('updated_at')!=stamp or not obj.get('checksum'):return None
    patch={k:v for k,v in obj.items() if k not in ('checksum','updated_at')}
    if not patch or any(not value_ok(k,x) for k,x in patch.items()):return None
    if reason=='ambiguous_order':
        if not compatible(data,patch):return None
        return ({**data,'external_games':patch['external_games']} if 'external_games' in patch and set(patch['external_games'])-set(data.get('external_games',[])) else data,True)
    if obj['checksum']!=checksum or not ranked(patch.get('similar_games'),gid):return None
    if not set(patch['similar_games'])<=set(data.get('similar_games',[])):return None
    keep=any(k!='similar_games' and isinstance(v,list) and set(data.get(k,[]))-set(v) for k,v in patch.items())
    return ({**data,'similar_games':patch['similar_games']},not keep)

def repair(db,apply):
    stats=Counter()
    keys=db.execute("""select native,reason,revision from unresolved where endpoint='games'
        and reason in ('verify_membership','ambiguous_order') order by native""").fetchall()
    for i in range(0,len(keys),32):
        with db:
            db.execute('begin immediate' if apply else 'begin')
            for g,r,v in keys[i:i+32]:
                row=db.execute("""select data,stamp,checksum,evidence from observation o join unresolved u using(endpoint,native)
                where o.endpoint='games' and o.native=? and reason=? and u.revision=? and o.revision=u.revision and blocked=0
                and not exists(select 1 from work where endpoint='games' and native=o.native)
                and not exists(select 1 from source_change where endpoint='games' and native=o.native)""",(g,r,v)).fetchone()
                if not row:stats['superseded_or_pending']+=1;continue
                data=json.loads(row[0])
                choice=decide(g,r,data,*row[1:])
                if not choice:stats['retained_'+r]+=1;continue
                new,clear=choice
                stats['clear_'+r if clear else 'partial_rank']+=1
                if new!=data:stats['changed_'+r]+=1
                if not apply:continue
                if new!=data:
                    db.execute("update observation set data=? where endpoint='games' and native=?",(dump(new),g))
                    mark(db,{g})
                    if r=='ambiguous_order':
                        from edges import TYPES
                        db.executemany('insert or ignore into inbound values(?,?,?)',((TYPES.index('external_games'),x,g) for x in set(new['external_games'])-set(data.get('external_games',[]))))
                if clear:
                    db.execute("delete from unresolved where endpoint='games' and native=? and reason=? and revision=?",(g,r,v))
                    if r=='ambiguous_order':db.execute('delete from scalar_receipt where native=? and revision=?',(g,v))
        if apply:time.sleep(.03)
    print(json.dumps(dict(stats=stats,sqlite_changes=db.total_changes)))
if __name__=='__main__':
    with (HOME/'local.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        db=sqlite3.connect((HOME/'receipts.db').as_uri()+'?mode=rw',uri=True)
        repair(db,'--apply' in sys.argv)
