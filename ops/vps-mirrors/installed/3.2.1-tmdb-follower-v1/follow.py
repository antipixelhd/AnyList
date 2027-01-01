from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import subprocess
import tempfile
import time
from stage_details import ingest, open_stage

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent/'3.1.2-tmdb-inventory-v1'
APP = '/srv/anylist-preview/beta'


def apply(db, stream, batch=200):
    summary = json.loads(next(stream))
    stats = Counter()
    rows = []
    read = 0
    def flush():
        now = datetime.now(timezone.utc)
        stats.update(ingest(db, rows, now, remove_before=now+timedelta(days=1)))
        rows.clear()
    for line in stream:
        kind,native,stamp,payload = line.split('\t',3)
        rows.append((kind,int(native),stamp,json.loads(payload)))
        read += 1
        if len(rows) == batch:
            flush()
    if read != summary['expected']:
        raise RuntimeError('incomplete reader')
    if rows or not read:
        flush()
    return dict(**summary, read=read, outcomes=stats,
                pending=db.execute('SELECT count(*) FROM pending_detail').fetchone()[0],
                staged=db.execute('SELECT count(*) FROM detail').fetchone()[0])


def main():
    start = time.monotonic()
    with (ROOT/'details-stage.lock').open('a') as lock, tempfile.TemporaryFile(mode='w+') as headers:
        fcntl.flock(lock,fcntl.LOCK_EX)
        path = ROOT/'authorized-details.sqlite3'
        with closing(open_stage(path)) as db:
            for row in db.execute('SELECT kind,native,observed FROM detail'):
                print(*row,file=headers)
            headers.seek(0)
            cmd=['sudo','-n','systemd-run','--collect','--wait','--pipe','--quiet',
                '--property=RuntimeMaxSec=55s','--property=User=anylist-beta','--property=Nice=15',
                '--property=WorkingDirectory='+APP+'/checkout/backend',
                '--property=EnvironmentFile=/etc/anylist-preview/providers.env',
                '--property=EnvironmentFile=/etc/anylist-preview/beta.env',
                APP+'/.venv/bin/python','-c',(HERE/'reader.py').read_text()]
            with subprocess.Popen(cmd, stdin=headers,stdout=subprocess.PIPE,text=True) as proc:
                summary = apply(db,proc.stdout)
                if proc.wait():
                    raise RuntimeError('beta reader failed')
            print(json.dumps(dict(**summary,sqlite_bytes=path.stat().st_size,
                                  seconds=round(time.monotonic()-start,3))),flush=True)


if __name__ == '__main__':
    main()
