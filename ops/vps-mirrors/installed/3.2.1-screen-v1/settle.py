from contextlib import closing,contextmanager
import fcntl,json,sqlite3,subprocess,sys,tempfile,time
from pathlib import Path
HERE=Path(__file__).resolve().parent
ROOT=HERE.parent/'3.1.2-tmdb-inventory-v1'
sys.path.insert(0,str(HERE.parent/'3.2.1-tmdb-follower-v1'))
from stage_details import FIELDS
APP='/srv/anylist-preview/beta'

@contextmanager
def locked():
    with (ROOT/'details-stage.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        yield

def settle(db,receipts):
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('''CREATE TABLE IF NOT EXISTS verified_projection(kind TEXT,native INTEGER,observed REAL,digest TEXT,
            PRIMARY KEY(kind,native))''')
        db.execute('''CREATE TRIGGER IF NOT EXISTS drop_expired_projection AFTER DELETE ON detail
            BEGIN DELETE FROM verified_projection WHERE kind=old.kind AND native=old.native; END''')
        db.execute('''CREATE TRIGGER IF NOT EXISTS drop_replaced_projection AFTER UPDATE ON detail
            BEGIN DELETE FROM verified_projection WHERE kind=old.kind AND native=old.native; END''')
        db.execute('CREATE TEMP TABLE IF NOT EXISTS proposed(kind TEXT,native INTEGER,observed REAL,digest TEXT,PRIMARY KEY(kind,native))')
        db.execute('DELETE FROM proposed')
        db.executemany('INSERT INTO proposed VALUES(?,?,?,?)',receipts)
        db.execute('''INSERT OR REPLACE INTO verified_projection
              SELECT t.* FROM proposed t CROSS JOIN detail d USING(kind,native,observed,digest)
              CROSS JOIN pending_detail p ON p.kind=t.kind AND p.native=t.native
              WHERE p.action='upsert' AND p.observed<=d.observed AND d.expires>unixepoch()''')
        return db.execute('''DELETE FROM pending_detail WHERE (kind,native) IN (
            SELECT t.kind,t.native FROM proposed t CROSS JOIN verified_projection v USING(kind,native,observed,digest)
            CROSS JOIN detail d USING(kind,native,observed,digest) WHERE d.expires>unixepoch())
            AND action='upsert' AND observed<=(SELECT d.observed FROM detail d
              WHERE d.kind=pending_detail.kind AND d.native=pending_detail.native)''').rowcount

def run(limit):
    start=time.monotonic()
    with (HERE/'settle.lock').open('a') as lock,closing(sqlite3.connect((ROOT/'authorized-details.sqlite3').as_uri()+'?mode=rw',uri=True,timeout=20)) as db:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        ids=db.execute("SELECT kind,native FROM pending_detail WHERE action='upsert' ORDER BY rowid LIMIT ?",(limit,)).fetchall()
        if not ids:
            print('No pending upserts')
            return
        with tempfile.TemporaryFile(mode='w+') as stream:
            json.dump(dict(allow=sorted(FIELDS),ids=ids),stream)
            stream.seek(0)
            cmd=['sudo','-n','systemd-run','--collect','--wait','--quiet','--pipe',
                 '--property=User=anylist-beta','--property=WorkingDirectory='+APP+'/checkout/backend',
                 '--property=EnvironmentFile=/etc/anylist-preview/beta.env','--property=Nice=15',
                 '--property=CPUQuota=65%','--property=MemoryMax=400M','--property=RuntimeMaxSec=1200',
                 APP+'/.venv/bin/python','-B','-c',(HERE/'projected.py').read_text()]
            checked=matched=0
            with subprocess.Popen(cmd,stdin=stream,stdout=subprocess.PIPE,text=True) as proc:
                batch=[]
                for line in proc.stdout:
                    kind,native,stamp,digest=line.split()
                    batch.append((kind,int(native),float(stamp),digest))
                    checked+=1
                    if len(batch)==1000:
                        with locked():
                            matched+=settle(db,batch)
                        batch.clear()
                        if checked%10000==0:
                            print(json.dumps(dict(checked=checked,matched=matched)),flush=True)
                if proc.wait():
                    raise RuntimeError('reader failed')
                if batch:
                    with locked():
                        matched+=settle(db,batch)
            print(json.dumps(dict(requested=len(ids),checked=checked,matched=matched,
                seconds=round(time.monotonic()-start,3),pending=db.execute('SELECT count(*) FROM pending_detail').fetchone()[0])))
if __name__=='__main__':
    run(int(sys.argv[1]))
