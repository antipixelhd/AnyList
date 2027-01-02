"""Private IGDB push observations, never authoritative withdrawals or mapping triggers."""
import asyncio
from contextlib import closing,asynccontextmanager
import json
import logging
import sqlite3
import time

# Only fields used by the approved game mirror. Relationship identifiers stay unexpanded.
GAME = frozenset('name slug summary game_type game_status first_release_date rating rating_count hypes aggregated_rating aggregated_rating_count total_rating total_rating_count parent_game version_parent cover platforms release_dates genres themes age_ratings keywords alternative_names game_localizations artworks screenshots external_games websites involved_companies collections franchises dlcs expansions standalone_expansions remakes remasters ports bundles similar_games'.split())
LINK = frozenset('game games company platform platform_family category external_game_source date_format release_region developer publisher porting supporting'.split())
ART = frozenset(('artworks','screenshots','covers'))
LIMIT = 128
WAIT = 60
RECOVER = 180


def prepare(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS candidate(
      endpoint TEXT,native INTEGER,revision INTEGER,facts TEXT,
      PRIMARY KEY(endpoint,native),
      FOREIGN KEY(endpoint,native) REFERENCES work(endpoint,native) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS source_change(
      endpoint TEXT,native INTEGER,revision INTEGER,first_at INTEGER,latest_at INTEGER,
      operations INTEGER,receipts INTEGER,facts TEXT,PRIMARY KEY(endpoint,native));
    CREATE INDEX IF NOT EXISTS source_age ON source_change(first_at);
    CREATE TABLE IF NOT EXISTS affected(
      endpoint TEXT,native INTEGER,game INTEGER,PRIMARY KEY(endpoint,native,game),
      FOREIGN KEY(endpoint,native) REFERENCES source_change(endpoint,native) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS arrival(
      revision INTEGER PRIMARY KEY,stamp INTEGER,endpoint TEXT,native INTEGER,operation TEXT,
      engagement INTEGER,staged INTEGER);
    CREATE INDEX IF NOT EXISTS unstaged ON arrival(endpoint,native,revision) WHERE staged IS NULL;
    CREATE INDEX IF NOT EXISTS timestamp_idx ON arrival(stamp);
    ''')


def record(db,endpoint,operation,native,revision,now,row):
    keys = GAME if endpoint=='games' else LINK
    if endpoint in ART:
        keys = keys | {'image_id'}
    fields = {k:v for k,v in row.items() if k in keys | {'updated_at','checksum'} and
              (type(v) in (str,int,float,bool) or (isinstance(v,list) and all(type(i) is int for i in v)))}
    if operation=='delete':
        fields={}
    bits=sum(1<<i for i,k in enumerate(('rating_count','hypes','total_rating','keywords')) if k in fields)
    db.execute('INSERT INTO arrival VALUES(?,?,?,?,?,?,NULL)',(revision,now,endpoint,native,operation,bits))
    db.execute('INSERT OR REPLACE INTO candidate VALUES(?,?,?,?)',
               (endpoint,native,revision,json.dumps(fields,allow_nan=False,separators=(',',':'))))


def drain(path):
    start=time.monotonic()
    with closing(sqlite3.connect(path,timeout=2)) as db,db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('BEGIN IMMEDIATE')
        rows=db.execute('''SELECT w.*,c.facts FROM work w LEFT JOIN candidate c
             ON c.endpoint=w.endpoint AND c.native=w.native AND c.revision=w.revision
             ORDER BY w.first_at LIMIT ?''',(LIMIT,)).fetchall()
        if not rows:
            return 0
        stamp=time.time_ns()//1000000
        db.executemany('''INSERT INTO source_change VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(endpoint,native) DO UPDATE SET
            revision=excluded.revision,latest_at=excluded.latest_at,
            operations=source_change.operations|excluded.operations,
            receipts=source_change.receipts+excluded.receipts,facts=excluded.facts''',rows)
        db.executemany('''INSERT OR IGNORE INTO affected SELECT endpoint,native,game FROM hints
                          WHERE endpoint=? AND native=?''',[row[:2] for row in rows])
        db.executemany('DELETE FROM work WHERE endpoint=? AND native=? AND revision=?',[row[:3] for row in rows])
        db.executemany(
            'UPDATE arrival SET staged=? WHERE endpoint=? AND native=? AND revision<=? AND staged IS NULL',
            [(stamp,*r[:3]) for r in rows])
        db.execute('DELETE FROM arrival WHERE revision<=(SELECT max(revision)-50000 FROM arrival)')
        db.execute('DELETE FROM arrival WHERE revision IN (SELECT revision FROM arrival WHERE stamp<? LIMIT 1000)',
                   (stamp-7*86400000,))
    print(json.dumps(dict(batch=len(rows),receipts=sum(r[6] for r in rows),
               oldest_ms=stamp-rows[0][3],elapsed_ms=round(1000*(time.monotonic()-start),2))),flush=True)
    return len(rows)


async def worker(path,wake):
    while True:
        try:
            try:
                await asyncio.wait_for(wake.wait(),RECOVER)
            except TimeoutError:
                pass
            else:
                await asyncio.sleep(WAIT)
            wake.clear()
            while await asyncio.to_thread(drain,path)==LIMIT:
                await asyncio.sleep(.2)
        except Exception as exc:
            logging.warning('stage deferred: %s',type(exc).__name__)
            await asyncio.sleep(5)
            wake.set()


def lifetime(path,wake):
    @asynccontextmanager
    async def lifespan(app):
        with closing(sqlite3.connect(path)) as db:
            if db.execute('SELECT 1 FROM work LIMIT 1').fetchone():
                wake.set()
        task=asyncio.create_task(worker(path,wake))
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
    return lifespan
