"""Beta title queue backed by the existing screen work database."""
import json,sqlite3,time,fcntl,sys,subprocess,hashlib,zlib,os
from contextlib import closing
from collections import Counter
from pathlib import Path
ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT.parent/'3.2.1-tvdb-local-v1'))
from local import SCREEN,APP
CAP=ROOT.parent/'3.1.2-tvdb-capture-v1'
PAUSE=CAP/'retry-after'
PREVIOUS=ROOT.parent/'3.2.1-tvdb-refresh-v1'
SLOW=PREVIOUS/'slow-until'
STAGE=ROOT.parent/'3.1.2-tmdb-inventory-v1'/'authorized-details.sqlite3'
WORK=SCREEN/'work.sqlite3'
def install(db):
    db.executescript('''PRAGMA synchronous=FULL;
    CREATE TABLE IF NOT EXISTS tvdb_delivery(kind TEXT,native INTEGER,revision INTEGER,
        flags INTEGER,prior REAL,stamp INTEGER,digest TEXT,body BLOB,PRIMARY KEY(kind,native));
    CREATE TABLE IF NOT EXISTS tvdb_result(kind TEXT,native INTEGER,revision INTEGER,
        state TEXT,inspected INTEGER,stamp INTEGER,digest TEXT,PRIMARY KEY(kind,native));
    CREATE INDEX IF NOT EXISTS tvdb_result_state ON tvdb_result(state);
    ''')
def plan(db,limit):
    return db.execute("""SELECT w.kind,w.native,w.revision,w.flags,a.observed FROM work w
        JOIN tvdb_assessment a USING(kind,native,revision)
        LEFT JOIN tvdb_result r USING(kind,native,revision)
        WHERE w.provider='tvdb' AND a.decision='stale' AND (w.flags & 4)=0
         AND (r.inspected IS NULL OR r.state='missing_link' OR r.inspected<unixepoch()-86400)
         AND NOT EXISTS (SELECT 1 FROM tvdb_delivery q WHERE q.kind=w.kind AND q.native=w.native)
        ORDER BY (r.state='missing_link') IS TRUE DESC,w.first,w.kind,w.native LIMIT ?""",(limit,)).fetchall()
def stage(db,row):
    kind,native,r,flags,prior=row['job']
    with db:
        if 'issue' in row:
            db.execute('INSERT OR REPLACE INTO tvdb_result VALUES(?,?,?,?,unixepoch(),NULL,NULL)',(kind,native,r,row['issue']))
            return row['issue']
        raw=row['raw']
        if type(raw.get('id'))!=int or raw['id']!=native:raise ValueError('invalid typed receipt')
        data=json.dumps(raw,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
        digest=hashlib.sha256(data).hexdigest()
        db.execute('INSERT INTO tvdb_delivery VALUES(?,?,?,?,?,?,?,?)',(kind,native,r,flags,prior,row['stamp'],digest,zlib.compress(data,2)))
        return 'staged'
def cmd(script,provider=False):
    args=['sudo','-n','systemd-run','--collect','--wait','--quiet','--pipe','-p','User=anylist-beta',
             '-p','Nice=15','-p','RuntimeMaxSec=260','-p','MemoryMax=500M','-p','CPUQuota=75%',
             '-p','NoNewPrivileges=yes','-p','ProtectSystem=strict','-p','WorkingDirectory='+APP+'/checkout/backend']
    if provider:args+=['-p','EnvironmentFile=/etc/anylist-preview/providers.env']
    else:args+=['-p','EnvironmentFile=/etc/anylist-preview/beta.env']
    return args+[APP+'/.venv/bin/python','-B','-u','-c',(ROOT/script).read_text()]
def until(path):
    return float(path.read_text()) if path.exists() else 0
def extend(path,deadline):
    temp=path.with_suffix('.next')
    temp.write_text(str(max(until(path),deadline)))
    os.replace(temp,path)
def fetch(db,jobs):
    if not jobs:return Counter()
    result=Counter()
    with (CAP/'worker.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return Counter(feed_active=1)
        if until(PAUSE)>time.time():return Counter(cooldown=1)
        # Leave time for the next scheduled feed to acquire its own lock.
        if time.time()%900>780:return Counter(feed_due=1)
        slow=until(SLOW)>time.time()
        time.sleep(.075)
        with subprocess.Popen(cmd('fetch.py',True),stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,stderr=subprocess.DEVNULL) as proc:
            proc.stdin.write(json.dumps(dict(jobs=jobs,slow=slow)))
            proc.stdin.close()
            for line in proc.stdout:
                msg=json.loads(line)
                if 'stop' in msg:
                    extend(PAUSE,time.time()+msg['delay'])
                    extend(SLOW,time.time()+msg['delay']+1800)
                    result[msg['stop']]+=1
                elif 'stats' in msg:print(json.dumps(msg),flush=True)
                else:
                    if tuple(msg['job']) not in jobs:raise ValueError('unexpected job')
                    result['bytes']+=len(line)
                    result[stage(db,msg)]+=1
            if proc.wait():raise RuntimeError('beta transport stopped')
        time.sleep(.075)
    return result
def finish(db,item,result):
    key=item['kind'],item['native']
    r,flags=item['revision'],item['flags']
    code=result[0]
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('DELETE FROM tvdb_delivery WHERE kind=? AND native=? AND revision=? AND stamp=?',(*key,r,item['stamp'])).rowcount:return 'duplicate'
        db.execute('INSERT OR REPLACE INTO tvdb_result VALUES(?,?,?,?,unixepoch(),?,?)',(*key,r,code,item['stamp'],item['digest']))
        live=db.execute("SELECT revision,flags,last FROM work WHERE provider='tvdb' AND kind=? AND native=?",key).fetchone()
        if not live or live[:2]!=(r,flags):return 'newer_pending'
        if code not in ('replay','updated','renewed'):
            if code in ('newer','superseded','missing','binding'):
                db.execute('DELETE FROM tvdb_assessment WHERE kind=? AND native=?',key)
            return 'held'
        db.execute('DELETE FROM tvdb_assessment WHERE kind=? AND native=? AND revision=?',(*key,r))
        for ref in item['raw'].get('remoteIds') or []:
            target=str(ref.get('id','')).strip()
            if ref.get('sourceName')=='TheMovieDB.com' and target.isascii() and target.isdecimal() and int(target)>0:
                db.execute("INSERT OR REPLACE INTO tvdb_dependency VALUES(?,?,?,'observed',?)",(*key,target,r))
        if flags!=2 or live[2]>=item['stamp']/1000:return 'dependency_pending'
        db.execute("DELETE FROM work WHERE provider='tvdb' AND kind=? AND native=? AND revision=? AND flags=2",(*key,r))
        return 'acknowledged'
def witness(db,item):
    if item['kind']!='series' or any(r.get('sourceName')=='TheMovieDB.com' for r in item['raw'].get('remoteIds') or [] if isinstance(r,dict)):return None
    ids=db.execute("SELECT target FROM tvdb_dependency WHERE kind=? AND native=? AND revision=? AND role='bound'",
        (item['kind'],item['native'],item['revision'])).fetchall()
    if len(ids)!=1:return None
    native=ids[0][0]
    with closing(sqlite3.connect(STAGE.as_uri()+'?mode=ro',uri=True,timeout=2)) as source:
        expected=source.execute("SELECT observed,digest FROM verified_projection WHERE kind='series' AND native=?",(native,)).fetchone()
        if expected:return [native,*expected]
def drain(db,limit):
    count=Counter()
    db.row_factory=sqlite3.Row
    batch=[dict(r) for r in db.execute('SELECT * FROM tvdb_delivery ORDER BY rowid LIMIT ?',(limit,))]
    db.row_factory=None
    if not batch:return count
    with subprocess.Popen(cmd('publish.py'),stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,stderr=subprocess.DEVNULL) as proc:
        for item in batch:
            key=item['kind'],item['native']
            live=db.execute("SELECT revision,flags FROM work WHERE provider='tvdb' AND kind=? AND native=?",key).fetchone()
            if live!=(item['revision'],item['flags']):
                count[finish(db,item,['superseded'])]+=1
                continue
            item['raw']=json.loads(zlib.decompress(item.pop('body')))
            item['witness']=witness(db,item)
            proc.stdin.write(json.dumps(item,separators=(',',':'))+'\n')
            proc.stdin.flush()
            line=proc.stdout.readline()
            if not line:raise RuntimeError('publisher interrupted')
            result=json.loads(line)
            count.update(result)
            if result[0].endswith('Error'):
                if sum(v for k,v in count.items() if k.endswith('Error'))>=3:break
                continue
            count[finish(db,item,result)]+=1
        proc.stdin.close()
        if proc.wait():raise RuntimeError('publisher failed')
    return count

def run(limit,fetch_only):
    if not 1<=limit<=128:raise ValueError('invalid bound')
    start=time.monotonic()
    with (PREVIOUS/'worker.lock').open('a') as lock,closing(sqlite3.connect(WORK,timeout=15)) as db:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        install(db)
        stats=Counter()
        if not db.execute('SELECT 1 FROM tvdb_delivery LIMIT 1').fetchone():
            stats.update(fetch(db,plan(db,limit)))
        if not fetch_only:stats.update(drain(db,limit))
        print(json.dumps(dict(stats=stats,delivery=db.execute('SELECT count(*) FROM tvdb_delivery').fetchone()[0],
             seconds=round(time.monotonic()-start,3))))
if __name__=='__main__':run(int(sys.argv[1]),'--fetch-only' in sys.argv)
