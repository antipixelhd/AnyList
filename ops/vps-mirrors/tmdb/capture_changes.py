"""Private, resumable ID-only journal for TMDB's completed change-list dates."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import sqlite3
import time

ROOT = Path(__file__).resolve().parent
KINDS = {'movie':'/movie/changes', 'series':'/tv/changes'}
# TMDB change lists have grown beyond the former 500-page guard.
MAX_CHANGE_PAGES = 5000


def journal(path):
    db=sqlite3.connect(path)
    db.executescript('''
        PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS cursor (
          day TEXT NOT NULL, kind TEXT NOT NULL, next_page INTEGER NOT NULL,
          reported_pages INTEGER, done INTEGER NOT NULL, PRIMARY KEY(day,kind)
        );
        CREATE TABLE IF NOT EXISTS pending (
          day TEXT NOT NULL, kind TEXT NOT NULL, id INTEGER NOT NULL, PRIMARY KEY(day,kind,id)
        );
    ''')
    columns = {row[1] for row in db.execute('PRAGMA table_info(cursor)')}
    if 'unstable' not in columns:
        with db:
            db.execute('ALTER TABLE cursor ADD COLUMN unstable INTEGER NOT NULL DEFAULT 0')
    return db


def begin(db, day):
    with db:
        db.executemany('INSERT OR IGNORE INTO cursor(day,kind,next_page,reported_pages,done) VALUES(?,?,1,NULL,0)', [(day,kind) for kind in KINDS])


def record(db, day, kind, expected, body):
    if not isinstance(body,dict) or body.get('page') != expected or not isinstance(body.get('results'),list):
        raise ValueError('Malformed or mismatched change-list page')
    pages = body.get('total_pages')
    if type(pages) is not int or pages < 0 or pages > MAX_CHANGE_PAGES or (expected > max(1,pages) and body['results']):
        raise ValueError('Invalid change-list continuation')
    identifiers = [row.get('id') if isinstance(row,dict) else None for row in body['results']]
    if any(type(native) is not int or native<=0 for native in identifiers):
        raise ValueError('Invalid change-list ID')
    if not identifiers and pages and expected<pages:
        raise ValueError('Empty nonterminal change-list page')
    with db:
        db.execute('BEGIN IMMEDIATE')
        cursor = db.execute('SELECT next_page,reported_pages,done,unstable FROM cursor WHERE day=? AND kind=?',(day,kind)).fetchone()
        if cursor is None or cursor[0]!=expected or cursor[2]:
            raise ValueError('Unexpected change-list cursor')
        unstable = bool(cursor[3] or (cursor[1] is not None and cursor[1]!=pages))
        db.executemany('INSERT OR IGNORE INTO pending VALUES (?,?,?)',
                       [(day,kind,native) for native in identifiers])
        db.execute('UPDATE cursor SET next_page=?,reported_pages=?,done=?,unstable=? WHERE day=? AND kind=?',
                   (expected+1,pages,int(expected>=pages),int(unstable),day,kind))


async def pull(db, day):
    from core.catalogue_providers import INTERVALS, ProviderHTTP
    from core import tmdb

    if not tmdb.settings.tmdb_api_key:
        raise ValueError('Missing project credential')
    starts = []

    async def record_start(request):
        starts.append(time.monotonic())

    INTERVALS['tmdb'] = 1.05
    client = ProviderHTTP().open_client()
    client.event_hooks={'request':[record_start]}
    http=ProviderHTTP(client=client)
    begin(db,day)
    async with client:
        for _ in range(24):
            work=db.execute('SELECT kind,next_page FROM cursor WHERE day=? AND done=0 ORDER BY next_page,kind LIMIT 1',
                            (day,)).fetchone()
            if work is None:
                break
            kind,page=work
            response=await http.request('tmdb','GET',tmdb.TMDB_BASE+KINDS[kind],
                headers=tmdb.get_headers(), params=dict(start_date=day,end_date=day,page=page),
                cache=False,attempts=1)
            try:
                record(db,day,kind,page,response)
            except ValueError as error:
                if isinstance(response,dict):
                    rows = response.get('results')
                    print(json.dumps(dict(validation=str(error),kind=kind,requested_page=page,
                          returned_page=response.get('page'),reported_pages=response.get('total_pages'),
                          rows=len(rows) if isinstance(rows,list) else None)),flush=True)
                raise
    print(json.dumps(dict(day=day, http_starts=len(starts), min_gap_ms=round(1000*min(
        (b-a for a,b in zip(starts,starts[1:])),default=0)),
        covered=dict(db.execute('SELECT kind,count(*) FROM pending WHERE day=? GROUP BY kind',(day,))),
        completed=dict(db.execute('SELECT kind,done AND NOT unstable FROM cursor WHERE day=?',(day,))),
        needs_reconciliation=dict(db.execute('SELECT kind,unstable FROM cursor WHERE day=?',(day,))))),flush=True)


if __name__ == '__main__':
    with (ROOT/'changes.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with closing(journal(ROOT/'typed-changes.sqlite3')) as db:
            date=(datetime.now(timezone.utc).date()-timedelta(days=1)).isoformat()
            try:
                asyncio.run(pull(db,date))
            except Exception as error:
                print('TMDB ID capture stopped:',type(error).__name__,getattr(error,'code',''),flush=True)
                raise SystemExit(1) from None


