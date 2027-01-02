"""Private source-change worklist. Publication and upstream access are separate."""
from contextlib import closing
from datetime import datetime,timezone,timedelta
from pathlib import Path
import sqlite3,json,fcntl,time,hashlib
HERE=Path(__file__).resolve().parent
TMDB=HERE.parent/'3.1.2-tmdb-inventory-v1'
TVDB=HERE.parent/'3.1.2-tvdb-capture-v1'
BATCH=500
NAMES={'series':'series','movies':'movie','episodes':'episode','seasons':'season','people':'person',
       'companies':'company','genres':'genre','translatedmovies':'translatedmovie',
       'translatedepisodes':'translatedepisode','translatedseries':'translatedseries',
       'translatedseasons':'translatedseason'}
FLAGS={'added':1,'policy_flags_changed':2,'candidate_absence':8,'changed':2}
def install(db):
    db.executescript('''PRAGMA synchronous=FULL;
    PRAGMA foreign_keys=ON;
    CREATE TABLE IF NOT EXISTS marker(source TEXT PRIMARY KEY,position INTEGER,anchor TEXT);
    CREATE TABLE IF NOT EXISTS seen(stream TEXT,token TEXT,seq INTEGER PRIMARY KEY AUTOINCREMENT,UNIQUE(stream,token));
    CREATE TABLE IF NOT EXISTS work(provider TEXT,kind TEXT,native INTEGER,first INTEGER,last INTEGER,
        flags INTEGER,revision INTEGER,PRIMARY KEY(provider,kind,native));
    CREATE INDEX IF NOT EXISTS priority ON work(first);
    CREATE TABLE IF NOT EXISTS link(provider TEXT,kind TEXT,native INTEGER,relation TEXT,dest_kind TEXT,dest INTEGER,
        PRIMARY KEY(provider,kind,native,relation,dest_kind,dest));
    CREATE TABLE IF NOT EXISTS signal(provider TEXT,kind TEXT,native INTEGER,revision INTEGER,flags INTEGER,
        stamp INTEGER,stream TEXT,PRIMARY KEY(provider,kind,native,revision));
    ''')
def token(row):
    return hashlib.sha256(json.dumps(row,separators=(',',':')).encode()).hexdigest()

def admit(db,stream,row):
    cur=db.execute('INSERT OR IGNORE INTO seen(stream,token) VALUES(?,?)',(stream,token(row)))
    if not cur.rowcount:
        return 0
    revision=cur.lastrowid
    dest=[]
    if stream=='tvdb':
        provider='tvdb'
        kind,native,stamp,operation,merge_kind,merge,parent=row
        kind=NAMES.get(kind,kind)
        flags={1:1,2:2,3:4}[operation]
        if bool(merge)!=bool(merge_kind):
            raise ValueError('incomplete merge')
        if merge:
            dest.append(('merge',NAMES.get(merge_kind,merge_kind),merge))
        if parent:
            dest.append(('parent','series',parent))
    else:
        provider='tmdb'
        day,kind,native,action=row
        if kind=='tv_series':
            kind='series'
        if kind not in ('movie','series'):
            raise ValueError('unknown title type')
        stamp=int(datetime.strptime(day,'%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp())
        flags=FLAGS[action]
    if type(native)!=int or native<=0 or type(stamp)!=int or stamp<=0 or not kind:
        raise ValueError('invalid event key')
    def enqueue(k,n,f):
        if not k or type(n)!=int or n<=0:
            raise ValueError('invalid target')
        db.execute('''INSERT INTO work VALUES(?,?,?,?,?,?,?) ON CONFLICT(provider,kind,native) DO UPDATE SET
          first=min(work.first,excluded.first),last=max(work.last,excluded.last),
          flags=work.flags|excluded.flags,revision=excluded.revision''',(provider,k,n,stamp,stamp,f,revision))
    enqueue(kind,native,flags)
    db.execute('INSERT INTO signal VALUES(?,?,?,?,?,?,?)',(provider,kind,native,revision,flags,stamp,stream))
    for role,dk,dn in dest:
        db.execute('INSERT OR IGNORE INTO link VALUES(?,?,?,?,?,?)',(provider,kind,native,role,dk,dn))
    # Revisit both ends on moves and merges even when the new signal omits the former parent.
    for dk,dn in db.execute('SELECT dest_kind,dest FROM link WHERE provider=? AND kind=? AND native=?',(provider,kind,native)):
        enqueue(dk,dn,16)
    return 1

def pull(db,src,stream,table,columns):
    state=db.execute('SELECT position,anchor FROM marker WHERE source=?',(stream,)).fetchone()
    pos=0
    if state:
        check=src.execute(f'SELECT {columns} FROM {table} WHERE rowid=?',(state[0],)).fetchone()
        if check and token(check)==state[1]:
            pos=state[0]
    count=0
    for _ in range(120):
        rows=src.execute(f'SELECT rowid,{columns} FROM {table} WHERE rowid>? ORDER BY rowid LIMIT ?',(pos,BATCH)).fetchall()
        if not rows:
            break
        with db:
            for item in rows:
                count+=admit(db,stream,item[1:])
            pos=rows[-1][0]
            db.execute('INSERT OR REPLACE INTO marker VALUES(?,?,?)',(stream,pos,token(rows[-1][1:])))
        if len(rows)<BATCH:
            break
        time.sleep(.02)
    return count

def inventory(db,src):
    count=0
    for _ in range(60):
        rows=src.execute('SELECT export_day,media_type,native,operation FROM pending ORDER BY export_day,media_type,native LIMIT ?',(BATCH,)).fetchall()
        if not rows:
            break
        with db:
            for row in rows:
                count+=admit(db,'inventory',row)
        # Keep export generation receipts. Ack only after FULL durable commit.
        with src:
            src.executemany('DELETE FROM pending WHERE export_day=? AND media_type=? AND native=? AND operation=?',rows)
        time.sleep(.02)
    return count

def main():
    start=time.monotonic()
    with (HERE/'screen.lock').open('a') as lock,closing(sqlite3.connect(HERE/'work.sqlite3')) as db:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        install(db)
        with closing(sqlite3.connect((TVDB/'capture.sqlite3').as_uri()+'?mode=ro',uri=True)) as src:
            tv=pull(db,src,'tvdb','events','kind,id,stamp,action,merge_kind,merge_id,parent_id')
        with closing(sqlite3.connect((TMDB/'typed-changes.sqlite3').as_uri()+'?mode=ro',uri=True)) as src:
            tm=pull(db,src,'tmdb','pending',"day,kind,id,'changed'")
        with closing(sqlite3.connect((TMDB/'outbox.sqlite3').as_uri()+'?mode=rw',uri=True)) as src:
            exports=inventory(db,src)
        print(json.dumps(dict(tvdb=tv,tmdb=tm,inventory=exports,
          work=dict(db.execute('SELECT provider,count(*) FROM work GROUP BY provider')),
          edges=dict(db.execute('SELECT relation,count(*) FROM link GROUP BY relation')),
          seconds=round(time.monotonic()-start,3))))
if __name__=='__main__':
    main()
