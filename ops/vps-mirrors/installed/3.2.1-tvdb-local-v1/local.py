import os,sys,sqlite3,subprocess,json,time,fcntl
from pathlib import Path
from contextlib import closing
from collections import Counter
ROOT=Path(__file__).resolve().parent
SCREEN=ROOT.parent/'3.2.1-screen-v1'
APP='/srv/anylist-preview/beta'
def setup(db):
    db.executescript('''PRAGMA synchronous=FULL;
    CREATE TABLE IF NOT EXISTS tvdb_assessment(kind TEXT,native INTEGER,revision INTEGER,
        inspected INTEGER,observed REAL,decision TEXT,link_state TEXT,genre_state TEXT,PRIMARY KEY(kind,native));
    CREATE TABLE IF NOT EXISTS tvdb_dependency(kind TEXT,native INTEGER,target TEXT,role TEXT,
        revision INTEGER,PRIMARY KEY(kind,native,target,role));
    CREATE TABLE IF NOT EXISTS checked_parent(native INTEGER PRIMARY KEY,revision INTEGER);
    ''')
def state(remote,links):
    if remote is None:return 'unknown'
    if any(not x.isascii() or not x.isdigit() or int(x)<1 for x in remote):return 'invalid'
    a,b=set(remote),set(links)
    if len(a)>1 or len(b)>1:return 'ambiguous'
    if not a:return 'missing_evidence' if b else 'none'
    if not b:return 'candidate'
    return 'agreement' if a==b else 'conflict'
def assess(row,flags,stamp):
    kind,native,bound,observed,remote,genres,links=row
    status=state(remote,links)
    categories='unknown' if genres is None else 'present' if genres else 'empty'
    if flags&4:decision='removal_review'
    elif not bound:decision='unbound'
    elif not observed:decision='missing_snapshot'
    elif observed<=stamp:decision='stale'
    elif status in ('conflict','ambiguous','candidate','invalid','missing_evidence'):decision='identity_review'
    elif status=='unknown' or categories=='unknown':decision='partial'
    elif flags&16:decision='dependency'
    else:decision='current'
    return decision,status,categories
def backfill(db,child,parent,version):
    if type(parent)!=int or parent<=0:raise ValueError('invalid parent')
    stored=db.execute("INSERT OR IGNORE INTO link VALUES('tvdb','episode',?,'parent','series',?)",(child,parent))
    if not stored.rowcount:return 0
    first,last,revision=version
    db.execute("""INSERT INTO work VALUES('tvdb','series',?,?,?,16,?)
        ON CONFLICT(provider,kind,native) DO UPDATE SET first=min(work.first,excluded.first),
        last=max(work.last,excluded.last),flags=work.flags|16,revision=max(work.revision,excluded.revision)""",
        (parent,first,last,revision))
    db.execute("DELETE FROM tvdb_assessment WHERE kind='series' AND native=?",(parent,))
    return 1
def select(db):
    return {(k,n):(f,l,r,flags) for k,n,f,l,r,flags in db.execute("""SELECT w.kind,w.native,w.first,w.last,w.revision,w.flags FROM work w
       LEFT JOIN tvdb_assessment a USING(kind,native)
       LEFT JOIN checked_parent p ON p.native=w.native
       WHERE w.provider='tvdb' AND ((w.kind IN ('movie','series') AND
            (a.revision IS NULL OR a.revision!=w.revision OR a.inspected<unixepoch()-86400))
         OR (w.kind='episode' AND (p.revision IS NULL OR p.revision!=w.revision)))
       ORDER BY w.first LIMIT 5000""")}
def save(db,jobs,rows):
    count=Counter()
    parents={}
    titles={}
    for row in rows:
        key=tuple(row[:2])
        if key not in jobs:raise ValueError('unrequested result')
        if key[0]=='episode':parents[key]=row[2]
        elif key in titles:raise ValueError('ambiguous join')
        else:titles[key]=row
    if len(titles)!=sum(k!='episode' for k,n in jobs):raise ValueError('incomplete result')
    with db:
        db.execute('BEGIN IMMEDIATE')
        for key,row in titles.items():
            first,last,r,flags=jobs[key]
            if db.execute("SELECT revision,flags FROM work WHERE provider='tvdb' AND kind=? AND native=?",key).fetchone()!=(r,flags):
                count['superseded']+=1
                continue
            decision,status,categories=assess(row,flags,last)
            db.execute('INSERT OR REPLACE INTO tvdb_assessment VALUES(?,?,?,unixepoch(),?,?,?,?)',(*key,r,row[3],decision,status,categories))
            for role,targets in (('observed',row[4] or []),('bound',row[6])):
                for target in targets:
                    if target.isascii() and target.isdigit() and int(target)>0:
                        db.execute('INSERT OR REPLACE INTO tvdb_dependency VALUES(?,?,?,?,?)',(*key,target,role,r))
            count[decision]+=1
        for key,version in jobs.items():
            if key[0]!='episode':continue
            if key in parents:count['new_old_links']+=backfill(db,key[1],parents[key],version[:3])
            db.execute('INSERT OR REPLACE INTO checked_parent VALUES(?,?)',(key[1],version[2]))
            count['episodes_checked']+=1
    return count
def main():
    start=time.monotonic()
    with (ROOT/'read.lock').open('a') as lock,closing(sqlite3.connect(SCREEN/'work.sqlite3',timeout=15)) as db:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        setup(db)
        jobs=select(db)
        if not jobs:
            print('No pending evidence reads')
            return
        req={'episode':[n for k,n in jobs if k=='episode'],'title':[(k,n) for k,n in jobs if k!='episode']}
        cmd=['sudo','-n','systemd-run','--collect','--wait','--quiet','--pipe','-p','User=anylist-beta',
         '-p','EnvironmentFile=/etc/anylist-preview/beta.env','-p','WorkingDirectory='+APP+'/checkout/backend',
         '-p','Nice=15','-p','RuntimeMaxSec=180','-p','MemoryMax=350M','-p','CPUQuota=50%',
         APP+'/.venv/bin/python','-B','-c',(ROOT/'evidence.py').read_text()]
        proc=subprocess.run(cmd,text=True,input=json.dumps(req),stdout=subprocess.PIPE,check=True)
        stats=save(db,jobs,[json.loads(line) for line in proc.stdout.splitlines()])
        print(json.dumps(dict(stats=stats,seconds=round(time.monotonic()-start,3))))
if __name__=='__main__':main()
