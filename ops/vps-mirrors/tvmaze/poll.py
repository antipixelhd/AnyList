"""Private TVmaze pilot. Use only under coordinated admission."""
import json,sqlite3,sys,os,time,fcntl,tempfile
from contextlib import closing
from datetime import datetime,timezone
from pathlib import Path
from capture_tvmaze import capture,OVERLAP,DAY,CACHE_DELAY,positive
from stage_tvmaze import stage,drain,LICENSE,FIELDS,encode
HERE=Path(__file__).resolve().parent
OLD=HERE.parent/'3.1.2-tvmaze-vps-capture-v1'
sys.path.append(str(OLD))
from acquire import write_json,COHORT
CREDIT=dict(source='TVmaze',url='https://www.tvmaze.com',license_url=LICENSE,
            changes='Selected show and episode references and normalized episode metadata for the AnyList pilot.')
FEED='/updates/shows?since=day'

def init(root):
    for name in ('source.sqlite3','capture.sqlite3'):
        target=root/name
        if not target.exists():
            with closing(sqlite3.connect((OLD/name).as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(root/(name+'.part'))) as dest:
                src.backup(dest)
            os.replace(root/(name+'.part'),target)

def state(root,ids,started):
    with closing(sqlite3.connect(root/'capture.sqlite3')) as db:
        cursor,scope=db.execute('SELECT covered_through,scope FROM capture WHERE id=1').fetchone()
        if json.loads(scope)!=list(ids):
            raise ValueError('Capture scope mismatch')
        queued=dict(db.execute('SELECT * FROM pending_show'))
        if not queued.keys()<=set(ids):
            raise ValueError('Unverified queued show')
        db.execute('CREATE TABLE IF NOT EXISTS checked(show INTEGER PRIMARY KEY, through INTEGER, inspected INTEGER)')
        checked={i:(u,t) for i,u,t in db.execute('SELECT * FROM checked')}
    with closing(sqlite3.connect(root/'source.sqlite3')) as source:
        scope,baseline=source.execute('SELECT scope,observed_at FROM checkpoint WHERE singleton=1').fetchone()
        if scope!=encode(ids) or baseline>=started:
            raise ValueError('Unexpected baseline or clock')
        absent=source.execute('SELECT min(first_absent_at) FROM episode WHERE retired=0').fetchone()[0]
        owners=dict(source.execute('SELECT native,show_id FROM episode WHERE retired=0'))
    return cursor,queued,checked,absent,owners

async def poll(root,ids,get,now=lambda:int(time.time())):
    ids=tuple(sorted(ids))
    if len(set(ids))!=6 or len(ids)!=6 or not all(map(positive,ids)):
        raise ValueError('Pilot scope mismatch')
    with (root/'poll.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        start=now()
        cursor,queued,checked,absent,owners=state(root,ids,start)
        gap=cursor-OVERLAP<start-DAY
        if start-CACHE_DELAY<=cursor:
            raise ValueError('Non-advancing feed clock')
        feed=await get(FEED)
        # Keep the last known good cursor until a gap has been fully reconciled.
        # Ordinary polls durably capture arrivals before episode retrieval.
        dbpath=root/'capture.sqlite3'
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            journal=Path(tmp)/'proposal.db' if gap else dbpath
            capture(journal,feed,ids,start,source_now=now())
            with closing(sqlite3.connect(journal)) as db:
                for show,stamp in db.execute('SELECT * FROM pending_show'):
                    queued[show]=max(queued.get(show,0),stamp)
        confirm=absent is not None and start-absent>CACHE_DELAY
        due={i for i in ids if gap or confirm or i not in checked or start-checked[i][1]>=DAY
             or queued.get(i,0)>checked[i][0]}
        requests=[[FEED,200]]
        sources={}
        while due-sources.keys():
            show=min(due-sources.keys())
            path=f'/shows/{show}/episodes?specials=1'
            raw=await get(path)
            if not isinstance(raw,list) or not raw:
                raise ValueError('Incomplete episode list')
            rows=[{k:r.get(k) for k in FIELDS}|dict(show_id=show) for r in raw]
            # Require both ends of a move, even if the feed only reported the destination.
            for row in rows:
                previous=owners.get(row['id'])
                if previous is not None and previous!=show:
                    if previous not in ids:
                        raise ValueError('Out-of-scope prior parent')
                    due.add(previous)
            sources[show]=dict(show_id=show,episode_rows=rows)
            requests.append([path,200])
        result=dict(changes={},seen=0)
        if sources:
            end=now()
            obs=dict(observed_at=datetime.fromtimestamp(end,timezone.utc).isoformat(),
                requests=requests,sources=list(sources.values()),attribution=CREDIT)
            result=stage(root/'source.sqlite3',obs,ids,inspected=sorted(due),independent=confirm)
            if result.get('skipped'):
                raise ValueError('Unverified observation')
            write_json(root/'latest-observation.json',obs)
        applied=0
        while (part:=drain(root/'source.sqlite3'))['processed']:
            applied+=part['processed']
        through=start-CACHE_DELAY
        with closing(sqlite3.connect(dbpath)) as db,db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            if gap and db.execute('UPDATE capture SET covered_through=? WHERE covered_through=? AND id=1',(through,cursor)).rowcount!=1:
                raise ValueError('Concurrent capture')
            for show in due:
                db.execute('INSERT OR REPLACE INTO checked VALUES(?,?,?)',(show,through,start))
            db.execute('''DELETE FROM pending_show WHERE EXISTS
                (SELECT 1 FROM checked WHERE show=show_id AND through>=source_stamp)''')
            pending=db.execute('SELECT count(*) FROM pending_show').fetchone()[0]
        return dict(gap=gap,confirmation=confirm,shows=len(due),requests=len(requests),applied=applied,
            rows=result['seen'],changes=result['changes'],pending=pending,cursor=through)

def scope():
    return sorted(item['tvmaze_id'] for item in json.loads((COHORT/'cohort.json').read_text()))
