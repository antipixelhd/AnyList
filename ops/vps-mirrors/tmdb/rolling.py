"""Bounded completed-day TMDB poller. Inject a shared-admission transport."""
import sys,sqlite3,fcntl
from pathlib import Path
from contextlib import closing
from datetime import date,timedelta
HERE=Path(__file__).resolve().parent
BASE=HERE.parent/'3.1.2-tmdb-inventory-v1'
sys.path.insert(0,str(BASE))
from capture_changes import journal,record,KINDS
FIRST=date(2026,12,10)
def prepare(db,today):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS sweep(day TEXT,kind TEXT,round TEXT,next_page INTEGER,
            pages INTEGER,total INTEGER,unstable INTEGER,phase TEXT,PRIMARY KEY(day,kind));
        CREATE TABLE IF NOT EXISTS sample(day TEXT,kind TEXT,id INTEGER,PRIMARY KEY(day,kind,id));
        CREATE TABLE IF NOT EXISTS missed(first TEXT PRIMARY KEY,last TEXT);
    ''')
    earliest=max(FIRST,today-timedelta(days=13))
    with db:
        db.execute('BEGIN IMMEDIATE')
        if earliest>FIRST:
            # Represent only actual holes. Never infer that surviving IDs are unchanged.
            start=None
            day=FIRST
            while day<earliest:
                done=db.execute("SELECT count(*) FROM sweep WHERE day=? AND phase='verified'",(day.isoformat(),)).fetchone()[0]
                if done!=2 and not start:start=day
                if start and (done==2 or day==earliest-timedelta(days=1)):
                    last=day-timedelta(days=int(done==2))
                    db.execute('INSERT OR REPLACE INTO missed VALUES(?,?)',(start.isoformat(),last.isoformat()))
                    start=None
                day+=timedelta(days=1)
        for offset in range((today-earliest).days):
            day=(earliest+timedelta(days=offset)).isoformat()
            for kind in KINDS:
                old=db.execute('SELECT round,phase FROM sweep WHERE day=? AND kind=?',(day,kind)).fetchone()
                if old and (old[0]>=today.isoformat() or old[1]=='running' or (old[1]=='verified' and day<(today-timedelta(days=2)).isoformat())):
                    continue
                db.execute('DELETE FROM sample WHERE day=? AND kind=?',(day,kind))
                db.execute("INSERT OR REPLACE INTO sweep VALUES(?,?,?,1,NULL,NULL,0,'running')",(day,kind,today.isoformat()))
    return earliest.isoformat()
def take(db,earliest):
    return db.execute("""SELECT day,kind,round,next_page,pages,total,unstable FROM sweep
        WHERE day>=? AND phase='running' ORDER BY day,next_page,kind LIMIT 1""",(earliest,)).fetchone()
def commit_page(db,item,body):
    day,kind,generation,page,pages,total,unstable=item
    # Reuse the original journal's page validator in isolation. Never advance
    # the real cursor outside the durable transaction that admits the IDs.
    with closing(journal(':memory:')) as check:
        check.execute('INSERT INTO cursor VALUES(?,?,?,?,0,?)',(day,kind,page,pages,unstable))
        check.commit()
        record(check,day,kind,page,body)
        end,changed=check.execute('SELECT done,unstable FROM cursor').fetchone()
        ids=check.execute('SELECT * FROM pending').fetchall()
    count=body.get('total_results')
    if type(body['page'])!=int or type(count)!=int or count<0:
        raise ValueError('Missing or invalid response counts')
    changed=bool(changed or total is not None and count!=total or len(ids)!=len(body['results']))
    with db:
        db.execute('BEGIN IMMEDIATE')
        current=db.execute("SELECT round,next_page,phase FROM sweep WHERE day=? AND kind=?",(day,kind)).fetchone()
        if current!=(generation,page,'running'):
            raise ValueError('Stale page')
        before=db.total_changes
        db.executemany('INSERT OR IGNORE INTO sample VALUES(?,?,?)',ids)
        changed=changed or db.total_changes-before!=len(ids)
        db.executemany('INSERT OR IGNORE INTO pending VALUES(?,?,?)',ids)
        if end:
            distinct=db.execute('SELECT count(*) FROM sample WHERE day=? AND kind=?',(day,kind)).fetchone()[0]
            changed=changed or distinct!=count
            db.execute('DELETE FROM sample WHERE day=? AND kind=?',(day,kind))
        phase=('retry' if changed else 'verified') if end else 'running'
        db.execute('UPDATE sweep SET next_page=?,pages=?,total=?,unstable=?,phase=? WHERE day=? AND kind=?',
            (page+1,body['total_pages'],count,int(changed),phase,day,kind))
        db.execute('INSERT OR REPLACE INTO cursor(day,kind,next_page,reported_pages,done,unstable) VALUES(?,?,?,?,?,?)',
            (day,kind,page+1,body['total_pages'],end,int(changed)))
async def poll(path,today,fetch,limit=24):
    if type(limit)!=int or not 1<=limit<=24:raise ValueError('Invalid slice')
    with (path.parent/'changes.lock').open('a') as lock,closing(journal(path)) as db:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        earliest=prepare(db,today)
        calls=0
        while calls<limit and (item:=take(db,earliest)):
            day,kind,_,page,*_=item
            body=await fetch(KINDS[kind],dict(start_date=day,end_date=day,page=page))
            commit_page(db,item,body)
            calls+=1
        return dict(pages=calls,states=dict(db.execute('SELECT phase,count(*) FROM sweep WHERE day>=? GROUP BY phase',(earliest,))),
            missed=db.execute('SELECT count(*) FROM missed').fetchone()[0])
