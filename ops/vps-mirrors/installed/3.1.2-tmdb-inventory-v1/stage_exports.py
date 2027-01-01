import argparse
import fcntl
import gzip
import hashlib
import json
import math
import os
import sqlite3
import tempfile
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from inventory_queue import enqueue_retained, pending_count

ROOT = Path(__file__).resolve().parent
REPORT = ROOT.parent/'progress-web-v1'/'worker-status'/'tmdb.json'
EXPORTS = ('movie','tv_series')
BASE = 'https://files.tmdb.org/p/exports'
MAX_COMPRESSED = 80 * 1024 * 1024
MAX_LINE = 16 * 1024
MAX_ROWS = 5_000_000


def report(phase, **data):
    detail=dict(phase=phase,updated_at=datetime.now(timezone.utc).isoformat(),**data)
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=REPORT.parent,delete=False) as out:
        json.dump(detail,out,sort_keys=True)
        out.write('\n')
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name,REPORT)


def fields(line):
    parsed=json.loads(line)
    native=parsed['id']
    adult=parsed.get('adult')
    video=parsed.get('video')
    pop=parsed.get('popularity')
    if type(native) is not int or native<=0:
        raise ValueError('Invalid export identity')
    if any(value is not None and type(value) is not bool for value in (adult,video)):
        raise ValueError('Invalid export flag')
    if pop is not None and (type(pop) not in (int,float) or not math.isfinite(pop) or pop<0):
        raise ValueError('Invalid popularity')
    return native,adult,video,pop


def download(source, day, path):
    request=urllib.request.Request(f'{BASE}/{source}_ids_{day:%m_%d_%Y}.json.gz',
        headers={'User-Agent':'AnyList catalogue/1 (https://github.com/antipixelhd/AnyList)'})
    digest=hashlib.sha256()
    size=0
    with urllib.request.urlopen(request,timeout=20) as res, path.open('xb') as out:
        if res.status!=200 or res.geturl()!=request.full_url:
            raise ValueError('Unexpected public export response')
        total=res.headers.get('Content-Length')
        if total is not None and not 0<int(total)<=MAX_COMPRESSED:
            raise ValueError('Export exceeds stage budget')
        while (part:=res.read(128*1024)):
            size+=len(part)
            if size>MAX_COMPRESSED:
                raise ValueError('Export exceeds stage budget')
            digest.update(part)
            out.write(part)
        if not size or total is not None and size!=int(total):
            raise ValueError('Truncated compressed export')
        return dict(source=source,compressed_bytes=size,sha256=digest.hexdigest(),
                   last_modified=res.headers.get('Last-Modified'))


def stage(db,source,path,previous_count=0,progress=None):
    rows=0
    batch=[]
    with gzip.open(path,'rb') as stream:
        while (line:=stream.readline(MAX_LINE+1)):
            if len(line)>MAX_LINE or not line.endswith(b'\n'):
                raise ValueError('Incomplete or oversized JSON line')
            batch.append((source,*fields(line)))
            rows+=1
            if rows>MAX_ROWS:
                raise ValueError('Export row budget exceeded')
            if len(batch)==5000:
                db.executemany('INSERT INTO inventory VALUES (?,?,?,?,?)',batch)
                batch.clear()
                if progress and rows%100_000==0:
                    progress(previous_count+rows)
    db.executemany('INSERT INTO inventory VALUES (?,?,?,?,?)',batch)
    if not rows:
        raise ValueError('Empty export')
    return rows


def reconcile(previous, current):
    # Compare complete inventories by typed source identity. Candidate removals
    # require confirmation from subsequent coverage or an authoritative detail.
    uri=previous.as_uri()+'?mode=ro'
    current.execute('ATTACH DATABASE ? AS prior',(uri,))
    added=current.execute('''
      SELECT i.media_type,count(*) FROM inventory i
      LEFT JOIN prior.inventory p ON p.media_type=i.media_type AND p.native=i.native
      WHERE p.native IS NULL GROUP BY i.media_type''').fetchall()
    missing=current.execute('''
      SELECT p.media_type,count(*) FROM prior.inventory p
      LEFT JOIN inventory i ON p.media_type=i.media_type AND p.native=i.native
      WHERE i.native IS NULL GROUP BY p.media_type''').fetchall()
    return dict(added=dict(added),candidate_absences=dict(missing))


def dated_inventories():
    files=[]
    for folder in ROOT.iterdir():
        if len(folder.name)!=10 or not folder.is_dir() or not (folder/'inventory.sqlite3').is_file():
            continue
        try:
            export_date=date.fromisoformat(folder.name)
        except ValueError:
            continue
        if folder.name==export_date.isoformat() and (folder/'manifest.json').is_file():
            files.append((export_date,folder))
    return sorted(files)


def show_latest():
    current=dated_inventories()
    if current:
        _, folder=current[-1]
        saved=json.loads((folder/'manifest.json').read_text())
        total=sum(source['rows'] for source in saved['exports'])
        report('staged',read=total,staged=total,pending=pending_count(ROOT/'outbox.sqlite3'),reason='inventory_only')


def reconcile_latest():
    ready=dated_inventories()
    if len(ready)<2:
        return None
    (prior_day,prior),(current_day,current)=ready[-2:]
    destination=ROOT/f'delta-{prior_day.isoformat()}-{current_day.isoformat()}'
    if destination.exists():
        return json.loads((destination/'manifest.json').read_text())
    with tempfile.TemporaryDirectory(prefix='.delta-',dir=ROOT) as folder:
        work=Path(folder)
        with sqlite3.connect(work/'membership.sqlite3',uri=True) as db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('ATTACH DATABASE ? AS prior',((prior/'inventory.sqlite3').as_uri()+'?mode=ro',))
            db.execute('ATTACH DATABASE ? AS current',((current/'inventory.sqlite3').as_uri()+'?mode=ro',))
            db.execute('''CREATE TABLE changes(
                media_type TEXT,native INTEGER,operation TEXT,PRIMARY KEY(media_type,native)) WITHOUT ROWID''')
            db.execute('''
                INSERT INTO changes
                SELECT c.media_type,c.native,'added' FROM current.inventory c
                LEFT JOIN prior.inventory p ON (p.media_type=c.media_type AND p.native=c.native)
                WHERE p.native IS NULL''')
            db.execute('''
                INSERT INTO changes
                SELECT p.media_type,p.native,'candidate_absence' FROM prior.inventory p
                LEFT JOIN current.inventory c ON (c.media_type=p.media_type AND c.native=p.native)
                WHERE c.native IS NULL''')
            db.execute('''
                INSERT INTO changes
                SELECT c.media_type,c.native,'policy_flags_changed' FROM current.inventory c
                JOIN prior.inventory p ON (p.media_type=c.media_type AND p.native=c.native)
                WHERE c.adult IS NOT p.adult OR c.video IS NOT p.video''')
            summary={}
            for operation,kind,count in db.execute('SELECT operation,media_type,count(*) FROM changes GROUP BY 1,2'):
                summary.setdefault(operation,{})[kind]=count
        manifest=dict(prior=prior_day.isoformat(),current=current_day.isoformat(),changes=summary,
            sha256=hashlib.sha256((work/'membership.sqlite3').read_bytes()).hexdigest())
        (work/'manifest.json').write_text(json.dumps(manifest,indent=2)+chr(10))
        work.rename(destination)
    return manifest


def run(day):
    promoted=ROOT/day.isoformat()
    if promoted.is_dir():
        saved=json.loads((promoted/'manifest.json').read_text())
        previous=sum(source['rows'] for source in saved['exports'])
        show_latest()
        print(json.dumps(dict(date=day.isoformat(),rows=previous,skipped=True)))
        return
    report('scanning',read=0)
    with tempfile.TemporaryDirectory(prefix='.stage-',dir=ROOT) as folder:
        work=Path(folder)
        db_path=work/'inventory.sqlite3'
        records=[]
        total=0
        with sqlite3.connect(db_path,uri=True) as db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('''CREATE TABLE inventory(media_type TEXT NOT NULL,native INTEGER NOT NULL,
                adult INTEGER,video INTEGER,popularity REAL,PRIMARY KEY(media_type,native)) WITHOUT ROWID''')
            for source in EXPORTS:
                compressed=work/f'{source}.json.gz'
                meta=download(source,day,compressed)
                meta['rows']=stage(db,source,compressed,total,
                    lambda count:report('scanning',read=count))
                total+=meta['rows']
                report('scanning',read=total)
                records.append(meta)
            if db.execute('SELECT count(*) FROM inventory').fetchone()[0]!=total:
                raise ValueError('Inventory count mismatch')
            before=sorted(p for p in ROOT.iterdir() if p.is_dir() and len(p.name)==10 and p.name<day.isoformat())
            changes=reconcile(before[-1]/'inventory.sqlite3',db) if before else None
        captured_at=datetime.now(timezone.utc).isoformat()
        manifest=dict(export_date=day.isoformat(),captured_at=captured_at,scope='public typed ID inventories',
                      exports=records,previous_membership_comparison=changes,sqlite_bytes=db_path.stat().st_size)
        (work/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')
        (work/'movie.json.gz').unlink()
        (work/'tv_series.json.gz').unlink()
        work.rename(promoted)
    show_latest()
    print(json.dumps(dict(date=day.isoformat(),rows=total,exports={row['source']:row['rows'] for row in records},
                         compressed_bytes=sum(row['compressed_bytes'] for row in records),sqlite_bytes=manifest['sqlite_bytes'],
                         manifest_sha256=hashlib.sha256((promoted/'manifest.json').read_bytes()).hexdigest(),
                         changes=changes)))


def prune_payloads():
    # Keep two dated inventories and two replayable diffs. The manifests stay
    # available to audit date coverage and to refetch official files if needed.
    for _,folder in dated_inventories()[:-2]:
        (folder/'inventory.sqlite3').unlink()
    deltas=sorted(folder for folder in ROOT.iterdir() if folder.is_dir()
        and folder.name.startswith('delta-') and (folder/'membership.sqlite3').is_file()
        and (folder/'manifest.json').is_file())
    for folder in deltas[:-2]:
        (folder/'membership.sqlite3').unlink()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='Stage the documented public TMDB ID inventories. No authenticated detail acquisition.')
    parser.add_argument('--day',type=date.fromisoformat,default=datetime.now(timezone.utc).date()-timedelta(days=1))
    parser.add_argument('--bounded-retention',action='store_true')
    args=parser.parse_args()
    with (ROOT/'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print('TMDB inventory already running')
            raise SystemExit(0) from None
        try:
            if args.day>=datetime.now(timezone.utc).date():
                raise ValueError('Use a completed export date')
            run(args.day)
            delta=reconcile_latest()
            if delta:
                print(json.dumps({'membership_delta':delta}))
            queued=enqueue_retained(ROOT)
            show_latest()
            print(json.dumps({'new_inventory_work':queued,'pending':pending_count(ROOT/'outbox.sqlite3')}))
            if args.bounded_retention:
                prune_payloads()
        except Exception as failure:
            report('paused',reason='validation')
            print('TMDB private inventory staging stopped: '+type(failure).__name__)
            raise SystemExit(1) from None
