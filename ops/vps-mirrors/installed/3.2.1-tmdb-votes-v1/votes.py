"""Resumable TMDB vote eligibility signals, with no baseline detail fetches."""
from transport import *
from datetime import timedelta
ROOT=Path(__file__).resolve().parent
SCREEN=ROOT.parent/'3.2.1-screen-v1'
sys.path.insert(0,str(SCREEN))
from screen import admit
HIST=Path('/var/lib/anylist-mirror/worker-status/tmdb-full-state.sqlite3')
WINDOWS=[('movie',250,499),('movie',500,999),('movie',1000,0),('series',250,0)]
def init(db,day):
    db.executescript('''PRAGMA synchronous=FULL;
    CREATE TABLE IF NOT EXISTS scan(day TEXT,kind TEXT,lo INTEGER,hi INTEGER,page INTEGER,pages INTEGER,
        total INTEGER,drift INTEGER,state TEXT,attempt INTEGER,after INTEGER,PRIMARY KEY(day,kind,lo));
    CREATE TABLE IF NOT EXISTS hit(day TEXT,kind TEXT,lo INTEGER,native INTEGER,PRIMARY KEY(day,kind,lo,native));
    CREATE TABLE IF NOT EXISTS found(day TEXT,kind TEXT,native INTEGER,PRIMARY KEY(day,kind,native));
    CREATE TABLE IF NOT EXISTS signal_outbox(day TEXT,kind TEXT,native INTEGER,PRIMARY KEY(day,kind,native));''')
    with db:
        db.executemany("INSERT OR IGNORE INTO scan VALUES(?,?,?,?,1,NULL,NULL,0,'due',1,0)",[(day,*s) for s in WINDOWS])
        for table in ('hit','found','scan'):
            db.execute(f"DELETE FROM {table} WHERE day<date(?,'-7 days')",(day,))
def next_page(db,day,now):
    return db.execute("""SELECT day,kind,lo,hi,page,pages,total,drift,attempt FROM scan WHERE day=? AND state='due' AND after<=?
       ORDER BY page,kind,lo LIMIT 1""",(day,now)).fetchone()
def query(job):
    day,k,lo,hi,page,*_=job
    args={'page':page,'vote_count.gte':lo,'sort_by':'vote_count.desc','include_adult':'false'}
    if hi:args['vote_count.lte']=hi
    if k=='movie':args['include_video']='false'
    else:args['include_null_first_air_dates']='true'
    return ('/discover/movie' if k=='movie' else '/discover/tv'),args
def commit(db,job,body,now):
    day,kind,lo,hi,page,pages,total,drift,attempt=job
    key=day,kind,lo
    if not isinstance(body,dict) or body.get('page')!=page or type(body.get('page'))!=int:raise ValueError('wrong page')
    extent,count,rows=body.get('total_pages'),body.get('total_results'),body.get('results')
    if type(extent)!=int or type(count)!=int or extent<0 or count<0 or not isinstance(rows,list):raise ValueError('missing extent')
    if extent>500:raise ValueError('split vote range before continuing')
    if not rows and count or len(rows)>20:raise ValueError('incomplete page')
    drift=bool(drift or (pages is not None and (pages!=extent or count!=total)) or extent!=(count+19)//20)
    ids=[]
    for row in rows:
        if not isinstance(row,dict) or type(row.get('id'))!=int or row['id']<=0:raise ValueError('bad id')
        votes=row.get('vote_count')
        if type(votes)!=int or votes<250 or row.get('adult') or row.get('video'):
            drift=True
            continue
        if votes<lo or hi and votes>hi:drift=True
        ids.append((*key,row['id']))
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT page,attempt,state FROM scan WHERE day=? AND kind=? AND lo=?",key).fetchone()!=(page,attempt,'due'):
            raise ValueError('stale page')
        before=db.total_changes
        db.executemany("INSERT OR IGNORE INTO hit VALUES(?,?,?,?)",ids)
        drift=drift or db.total_changes-before!=len(ids)
        for d,k,l,n in ids:
            if db.execute('INSERT OR IGNORE INTO found VALUES(?,?,?)',(d,k,n)).rowcount:
                db.execute('INSERT INTO signal_outbox VALUES(?,?,?)',(d,k,n))
        state='due'
        after=0
        if page>=extent:
            observed=db.execute('SELECT count(*) FROM hit WHERE day=? AND kind=? AND lo=?',key).fetchone()[0]
            drift=drift or observed!=count
            state='drift' if drift else 'verified'
            if drift and attempt<2:
                db.execute('DELETE FROM hit WHERE day=? AND kind=? AND lo=?',key)
                page,extent,count,drift,state,attempt,after=0,None,None,False,'due',attempt+1,now+3600
        db.execute('UPDATE scan SET page=?,pages=?,total=?,drift=?,state=?,attempt=?,after=? WHERE day=? AND kind=? AND lo=?',
            (page+1,extent,count,int(drift),state,attempt,after,*key))
def deliver(db,dest):
    if not db.execute("SELECT 1 FROM signal_outbox LIMIT 1").fetchone():
        return dict(checked=0,admitted=0,conflict=0)
    try:
        dest.execute('PRAGMA synchronous=FULL')
        dest.execute('ATTACH ? as src',((BASE/'authorized-details.sqlite3').as_uri()+'?mode=ro',))
        dest.execute('ATTACH ? as hist',(HIST.as_uri()+'?mode=ro',))
        return flush(db,dest)
    except sqlite3.OperationalError as e:
        if e.sqlite_errorcode & 255 not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):raise
        return dict(deferred=db.execute("SELECT COUNT(*) FROM signal_outbox").fetchone()[0])
def flush(db,dest):
    stats=dict(checked=0,admitted=0,conflict=0)
    while True:
        batch=db.execute('SELECT day,kind,native FROM signal_outbox ORDER BY rowid LIMIT 500').fetchall()
        if not batch:break
        with dest:
            dest.execute('BEGIN')
            for d,k,n in batch:
                stats['checked']+=1
                if dest.execute('SELECT 1 FROM src.detail WHERE kind=? AND native=? AND expires>unixepoch()',(k,n)).fetchone():continue
                if dest.execute("SELECT 1 FROM hist.skipped WHERE kind=? AND native=? AND reason='conflict'",(k,n)).fetchone():
                    stats['conflict']+=1
                    continue
                stats['admitted']+=admit(dest,'votes',(d,k,n,'changed'))
        with db:db.executemany('DELETE FROM signal_outbox WHERE day=? AND kind=? AND native=?',batch)
    return stats
async def run(limit):
    day=datetime.now(timezone.utc).date().isoformat()
    with (ROOT/'votes.lock').open('a') as lock,closing(sqlite3.connect(ROOT/'scan.sqlite3')) as db,closing(sqlite3.connect(SCREEN/'work.sqlite3',timeout=15)) as dest:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        init(db,day)
        try:
            if next_page(db,day,int(time.time())):
                with dispatch() as tr:
                    start=time.monotonic()
                    for i in range(limit):
                        job=next_page(db,day,int(time.time()))
                        if not job or time.monotonic()-start>33:break
                        commit(db,job,await tr.fetch(*query(job)),int(time.time()))
        except BlockingIOError:print('Updater active, continue next slice')
        finally:
            print(json.dumps(dict(**deliver(db,dest),status=db.execute('select kind,lo,page,pages,total,drift,state,attempt from scan where day=?',(day,)).fetchall(),
               found=db.execute('select kind,count(*) from found where day=? group by 1',(day,)).fetchall())))
if __name__=='__main__':asyncio.run(run(min(256,int(sys.argv[1]))))
