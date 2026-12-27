import asyncio
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
MIRROR = ROOT.parent
COHORT = MIRROR/'3.1.2-tvmaze-cohort-v1'
REPORT = MIRROR/'progress-web-v1'/'worker-status'/'tvmaze.json'
HOST = 'https://api.tvmaze.com'
SEP = 1.05

sys.path.insert(0,str(MIRROR/'3.1.2-tvmaze-v1'))
sys.path.insert(0,str(MIRROR/'3.1.2-tvmaze-episode-stage-v2'))
from capture_tvmaze import capture
from stage_tvmaze import stage, drain


def clock():
    return datetime.now(timezone.utc)


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,delete=False) as out:
        json.dump(value,out,sort_keys=True,ensure_ascii=False)
        out.write('\n')
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name,path)


def report(phase, **data):
    write_json(REPORT,dict(phase=phase,updated_at=clock().isoformat(),**data))


def positive(value):
    return type(value) is int and value>0


def beta_only():
    url=urlsplit(os.environ['DATABASE_URL'])
    host=url.hostname
    if not host or (host!='localhost' and not ipaddress.ip_address(host).is_loopback):
        raise ValueError('Unexpected database host')
    if not re.fullmatch(r'[A-Za-z0-9_]*beta[A-Za-z0-9_]*',url.path.lstrip('/')):
        raise ValueError('Unexpected database name')


async def run():
    beta_only()
    from core.catalogue_providers import ProviderHTTP
    from core.game_work import Priority, work_context
    from db import AsyncSessionLocal, engine
    cohort=json.loads((COHORT/'cohort.json').read_text())
    ids=sorted(row['tvmaze_id'] for row in cohort)
    if len(ids)!=6 or len(set(ids))!=6 or not all(map(positive,ids)):
        raise ValueError('Pilot scope mismatch')
    capture_db=ROOT/'capture.sqlite3'
    source_db=ROOT/'source.sqlite3'
    # Initialize the private projection and overlap cursor by copying the prior verified state.
    # This never edits the saved evidence, and later runs reuse the local cursor.
    for source,dest in ((COHORT/'capture.sqlite3',capture_db),
            (MIRROR/'3.1.2-tvmaze-episode-stage-v2'/'stage.sqlite3',source_db)):
        if not dest.exists():
            with sqlite3.connect(source.as_uri()+'?mode=ro',uri=True) as original, sqlite3.connect(dest) as target:
                original.backup(target)
    rows=[]
    requests=[]
    times=[]
    last_finished=None
    app=ProviderHTTP(session_factory=AsyncSessionLocal)

    async def get(path):
        nonlocal last_finished
        if last_finished is not None:
            await asyncio.sleep(max(0,SEP-(time.monotonic()-last_finished)))
        times.append(time.monotonic())
        args=dict(cache=False,attempts=1)
        data=await app.request('tvmaze','GET',HOST+path,**args)
        last_finished=time.monotonic()
        requests.append([path,200])
        return data

    report('scanning',read=0)
    try:
        feed_started=int(time.time())
        with work_context(Priority.RETRY,'mirror-maintenance'):
            updates=await get('/updates/shows?since=day')
            # Establish capture before any baseline episode query.
            capture(capture_db,updates,ids,feed_started)
            for show in ids:
                path=f'/shows/{show}/episodes?specials=1'
                source=await get(path)
                if not isinstance(source,list) or not source:
                    raise ValueError('Incomplete episode list')
                projected=[{field:episode.get(field) for field in
                    ('id','name','season','number','type','airdate','airstamp','runtime','url')}|{'show_id':show}
                    for episode in source]
                rows.append(dict(show_id=show,episode_rows=projected))
                report('scanning',read=sum(len(row['episode_rows']) for row in rows))
        observation=dict(observed_at=clock().isoformat(),sources=rows,requests=requests,
            attribution={'source':'TVmaze','url':'https://www.tvmaze.com',
                         'license_url':'https://creativecommons.org/licenses/by-sa/4.0/',
                         'changes':'Projected selected source facts for the verified AnyList episode pilot.'})
        filename=ROOT/f'observation-{clock().strftime("%Y%m%dT%H%M%SZ")}.json'
        write_json(filename,observation)
        result=stage(source_db,observation,ids)
        applied=0
        while (part:=drain(source_db))['processed']:
            applied+=part['processed']
        with sqlite3.connect(source_db) as db:
            total=db.execute('SELECT count(*) FROM published_episode').fetchone()[0]
            pending=db.execute('SELECT count(*) FROM pending').fetchone()[0]
        with sqlite3.connect(capture_db) as db:
            checkpoint=db.execute('SELECT covered_through FROM capture WHERE id=1').fetchone()[0]
        stats=dict(rows=result['seen'],staged=total,pending=pending,applied=applied,
            shows=len(ids),requests=len(requests),observation_sha256=hashlib.sha256(filename.read_bytes()).hexdigest(),
            cursor_at=datetime.fromtimestamp(checkpoint,timezone.utc).isoformat(),
            min_client_entry_spacing_ms=round(min(right-left for left,right in zip(times,times[1:]))*1000))
        write_json(ROOT/'latest-success.json',stats)
        report('staged',read=result['seen'],staged=total,pending=pending,reason='bounded_capture')
        print(json.dumps(stats))
    finally:
        await engine.dispose()


if __name__=='__main__':
    try:asyncio.run(run())
    except Exception as failure:
        report('paused',reason='quota' if getattr(failure,'code',None)=='rate_limited' else 'validation')
        print('TVmaze private capture stopped: '+type(failure).__name__)
        raise SystemExit(1) from None
