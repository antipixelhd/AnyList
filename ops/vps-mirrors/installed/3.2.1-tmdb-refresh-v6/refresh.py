from candidate import attach,candidates,qualify
from extras import EXTRA,selected
"""One private TMDB refresh lane for mirror changes and retention maintenance."""
from pathlib import Path
import sys,time,json,sqlite3,asyncio,hashlib,subprocess
from contextlib import closing
from datetime import datetime,timezone
from collections import Counter
ROOT=Path(__file__).resolve().parent
SCREEN=ROOT.parent/'3.2.1-screen-v1'
sys.path.insert(0,str(SCREEN))
from settle import settle,locked
from stage_details import FIELDS,expiry,ingest,open_stage
from update import BASE,APP,dispatch
from screen import install
STAGE=BASE/'authorized-details.sqlite3'
WORK=SCREEN/'work.sqlite3'
def setup(db):
    db.executescript('''PRAGMA synchronous=FULL;
    CREATE TABLE IF NOT EXISTS outcome(kind TEXT,native INTEGER,revision INTEGER,code TEXT,stamp INTEGER,
          PRIMARY KEY(kind,native));
    CREATE TABLE IF NOT EXISTS delivery(kind TEXT,native INTEGER,revision INTEGER,observed REAL,
         expires INTEGER,digest TEXT,prior TEXT,facts TEXT,PRIMARY KEY(kind,native));
    CREATE INDEX IF NOT EXISTS expires_delivery ON delivery(expires);
    CREATE INDEX IF NOT EXISTS signal_source ON signal(stream,kind,native);''')
def ack(db,kind,native,revision,code):
    db.execute('INSERT OR REPLACE INTO outcome VALUES(?,?,?,?,unixepoch())',(kind,native,revision,code))
    if code in ('reused','renewed','updated','replay','admitted','outside','excluded'):
        return db.execute("""DELETE FROM work WHERE provider='tmdb' AND kind=? AND native=?
             AND revision=? AND flags IN (1,2,3)""",(kind,native,revision)).rowcount
    return 0
def plan(db,limit):
    with db:
        db.execute('DELETE FROM delivery WHERE expires<=unixepoch()')
        existing=db.execute("""SELECT w.kind,w.native,w.revision FROM work w
          CROSS JOIN src.verified_projection v USING(kind,native)
          WHERE w.provider='tmdb' AND w.flags=2 AND v.observed>=w.last+86400
          AND NOT EXISTS(SELECT 1 FROM signal s WHERE s.provider=w.provider AND s.kind=w.kind AND s.native=w.native
            AND s.stream='inventory' AND s.revision=w.revision)
          AND NOT EXISTS(SELECT 1 FROM delivery q WHERE q.kind=w.kind AND q.native=w.native)
          LIMIT 500""").fetchall()
        reused=sum(ack(db,*key,'reused') for key in existing)
    due=db.execute("""SELECT d.kind,d.native,0,v.digest FROM src.detail d
       CROSS JOIN src.verified_projection v USING(kind,native)
       LEFT JOIN outcome o ON o.kind=d.kind AND o.native=d.native
       WHERE d.expires BETWEEN unixepoch() AND unixepoch()+14*86400
       AND (o.stamp IS NULL OR o.stamp<unixepoch()-86400)
       AND NOT EXISTS(SELECT 1 FROM delivery q WHERE q.kind=d.kind AND q.native=d.native)
       ORDER BY d.expires LIMIT ?""",(max(1,limit//4),)).fetchall()
    changed=db.execute("""SELECT w.kind,w.native,w.revision,v.digest FROM work w
       CROSS JOIN src.verified_projection v USING(kind,native)
       LEFT JOIN outcome o ON o.kind=w.kind AND o.native=w.native
       WHERE w.provider='tmdb' AND w.flags IN (1,2,3) AND
         (w.flags!=2 OR v.observed<w.last+86400 OR EXISTS(
           SELECT 1 FROM signal s WHERE s.provider=w.provider AND s.kind=w.kind AND s.native=w.native
             AND s.stream='inventory' AND s.revision=w.revision))
       AND (o.revision IS NULL OR o.revision!=w.revision OR o.stamp<unixepoch()-86400)
       AND NOT EXISTS(SELECT 1 FROM delivery q WHERE q.kind=w.kind AND q.native=w.native)
       ORDER BY w.first,w.kind,w.native LIMIT ?""",(limit-len(due),)).fetchall()
    return reused,list({item[:2]:item for item in due+changed}.values())
def fields(kind,old):
    return ['external_ids','credits','keywords','release_dates' if kind=='movie' else 'content_ratings']+[
        k for k in ('recommendations','alternative_titles','translations') if k in old]
def validate(kind,native,raw,required):
    return (isinstance(raw,dict) and type(raw.get('id'))==int and raw.get('id')==native
        and isinstance(raw.get('title' if kind=='movie' else 'name'),str)
        and isinstance(raw.get('adult'),bool) and isinstance(raw.get('genres'),list)
        and isinstance(raw.get('production_companies'),list)
        and all(isinstance(raw.get(k),dict) and 'status_code' not in raw[k] for k in required)
        and all(isinstance(raw['credits'].get(k),list) for k in ('crew','cast'))
        and 'imdb_id' in raw['external_ids'] and (kind!='series' or 'tvdb_id' in raw['external_ids'])
        and isinstance(raw['keywords'].get('keywords' if kind=='movie' else 'results'),list)
        and all(isinstance(raw[k].get('results'),list) for k in ('release_dates','content_ratings','recommendations') if k in required))
async def stage(db,transport,item):
    kind,native,revision,prior=item
    row=db.execute('SELECT facts,observed FROM src.detail WHERE kind=? AND native=? AND digest=? AND expires>unixepoch()',(kind,native,prior)).fetchone()
    if prior=='new':row=('{}',None)
    if not row:return 'superseded'
    old=json.loads(row[0])
    required=fields(kind,old)
    path='/movie/' if kind=='movie' else '/tv/'
    result=await transport.request(path+str(native),{'append_to_response':','.join(required)})
    raw=result.get('data')
    with db:
        if not validate(kind,native,raw,required):
            reason='not_found' if result.get('error')=='not_found' else 'partial'
            ack(db,kind,native,revision,reason)
            return reason
        if prior=='new':
            decision=qualify(raw,kind)
            if decision!='qualified':
                ack(db,kind,native,revision,decision)
                return decision
        stamp=datetime.fromisoformat(result['observed'])
        stamp=stamp.replace(microsecond=stamp.microsecond//1000*1000)
        fresh={k:v for k,v in raw.items() if k in FIELDS or k in EXTRA}
        facts=json.dumps(selected(fresh),ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
        db.execute('INSERT INTO delivery VALUES(?,?,?,?,?,?,?,?)',(kind,native,revision,stamp.timestamp(),
           int(expiry(stamp).timestamp()),hashlib.sha256(facts.encode()).hexdigest(),prior,
               json.dumps([row[1],fresh],ensure_ascii=False,separators=(',',':'),allow_nan=False)))
    return 'staged'
def publish(batch):
    cmd=['sudo','-n','systemd-run','--collect','--wait','--quiet','--pipe','-p','User=anylist-beta',
         '-p','EnvironmentFile=/etc/anylist-preview/beta.env','-p','WorkingDirectory='+APP+'/checkout/backend',
         '-p','Nice=15','-p','RuntimeMaxSec=200','-p','MemoryMax=500M','-p','CPUQuota=65%',
         '-p','Environment=DATABASE_POOL_SIZE=2',APP+'/.venv/bin/python','-B','-c',(ROOT/'publish.py').read_text()]
    payload=''.join(json.dumps(x,ensure_ascii=False)+'\n' for x in batch)
    proc=subprocess.run(cmd,text=True,input=payload,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,check=True)
    codes=[json.loads(line) for line in proc.stdout.splitlines()]
    if len(codes)!=len(batch):raise RuntimeError('short receipt')
    return codes
def drain(db,limit,writer=publish):
    db.row_factory=sqlite3.Row
    batch=[dict(r) for r in db.execute('SELECT * FROM delivery WHERE expires>unixepoch() ORDER BY rowid LIMIT ?',(limit,))]
    db.row_factory=None
    if not batch:return Counter()
    for x in batch:
        body=json.loads(x.pop('facts'))
        if isinstance(body,list):x['prior_observed'],x['raw']=body
        else:x['raw']=body
    keep=[]
    for item in batch:
        if item['prior']=='new' and not db.execute("SELECT 1 FROM work WHERE provider='tmdb' AND kind=? AND native=? AND revision=? AND flags IN (1,2,3)",(item['kind'],item['native'],item['revision'])).fetchone():
            with db:db.execute('DELETE FROM delivery WHERE kind=? AND native=? AND observed=?',(item['kind'],item['native'],item['observed']))
        else:keep.append(item)
    batch=keep
    if not batch:return Counter()
    codes=writer(batch)
    result=Counter(codes)
    ok=[x for x,c in zip(batch,codes) if c in ('renewed','updated','replay','admitted')]
    if ok:
        with locked(),closing(open_stage(STAGE)) as dest:
            receipts=[]
            for x in ok:
                receipts.append((x['kind'],x['native'],x['observed'],x['digest']))
            ingest(dest,[(x['kind'],x['native'],datetime.fromtimestamp(x['observed'],timezone.utc).isoformat(),x['raw']) for x in ok],
                datetime.now(timezone.utc))
            with dest:
                dest.executemany("""INSERT OR IGNORE INTO pending_detail SELECT kind,native,observed,'upsert'
                  FROM detail WHERE kind=? AND native=? AND observed=? AND digest=?""",receipts)
            result['settled']=settle(dest,receipts)
            if result['settled']!=len(ok):
                for i,x in enumerate(batch):
                    if codes[i] in ('renewed','updated','replay','admitted') and not dest.execute('SELECT 1 FROM verified_projection WHERE kind=? AND native=? AND observed=? AND digest=?',
                            (x['kind'],x['native'],x['observed'],x['digest'])).fetchone():
                        codes[i]='superseded'
    with db:
        for x,code in zip(batch,codes):
            key=x['kind'],x['native']
            if code in ('DBAPIError','OperationalError','TimeoutError'):continue
            if db.execute('DELETE FROM delivery WHERE kind=? AND native=? AND digest=?',(*key,x['digest'])).rowcount:
                result['acknowledged']+=ack(db,*key,x['revision'],code)
    return result
async def run(limit):
    if not 1<=limit<=128:raise ValueError('invalid bound')
    with dispatch() as transport,closing(sqlite3.connect(WORK,timeout=10)) as db:
        setup(db)
        db.execute('ATTACH DATABASE ? AS src',(STAGE.as_uri()+'?mode=ro',))
        totals=Counter()
        with db:db.execute('DELETE FROM delivery WHERE expires<=unixepoch()')
        if db.execute('SELECT 1 FROM delivery LIMIT 1').fetchone():
            totals.update(drain(db,limit))
        else:
            new=candidates(db,max(1,limit//2)) if attach(db,BASE) else []
            reused,items=plan(db,limit-len(new)) if limit>len(new) else (0,[])
            items+=new
            totals['candidates']=len(new)
            totals['reused']=reused
            for item in items:
                totals[await stage(db,transport,item)]+=1
            totals.update(drain(db,limit))
        print(json.dumps(dict(totals=totals,pending=db.execute("SELECT count(*) FROM work WHERE provider='tmdb'").fetchone()[0],
            delivery=db.execute('SELECT count(*) FROM delivery').fetchone()[0])),flush=True)
if __name__=='__main__':
    try:asyncio.run(run(int(sys.argv[1])))
    except BlockingIOError:print('TMDB dispatch busy, work retained')
    except RuntimeError as exc:
        if str(exc)!='cooldown':raise
        print('TMDB cooldown active, work retained')
