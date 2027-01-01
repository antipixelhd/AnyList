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
RECOVER = 60


def prepare(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS evidence(endpoint TEXT,native INTEGER,revision INTEGER,op INTEGER,fields TEXT,
        PRIMARY KEY(endpoint,native,revision));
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
    INSERT OR IGNORE INTO evidence SELECT endpoint,native,revision,operations,facts FROM source_change
        WHERE NOT EXISTS (SELECT 1 FROM evidence e WHERE e.endpoint=source_change.endpoint AND e.native=source_change.native AND e.revision=source_change.revision);
    INSERT OR IGNORE INTO evidence SELECT w.endpoint,w.native,w.revision,w.operations,c.facts
        FROM work w LEFT JOIN candidate c ON c.endpoint=w.endpoint AND c.native=w.native AND c.revision=w.revision;
    ''')


def record(db,endpoint,operation,native,revision,now,row):
    keys = GAME if endpoint=='games' else LINK
    if endpoint in ART:
        keys = keys | {'image_id','width','height','image_type','artwork_type','animated'}
    if endpoint in ('companies','collections','franchises','alternative_names','game_localizations','genres','themes','characters','platforms','platform_families','external_game_sources'):
        keys=keys|{'name'}
    if endpoint=='external_games':
        keys=keys|{'uid'}
    if endpoint=='release_dates':
        keys=keys|{'date','m','y','status'}
    if endpoint=='age_ratings':
        keys=keys|{'organization','rating_category'}
    if endpoint=='game_types':
        keys=keys|{'type'}
    fields = {k:v for k,v in row.items() if k in keys | {'updated_at','checksum'} and
              (type(v) in (str,int,float,bool) or (isinstance(v,list) and all(type(i) is int for i in v)))}
    if operation=='delete':
        fields={}
    bits=sum(1<<i for i,k in enumerate(('rating_count','hypes','total_rating','keywords')) if k in fields)
    db.execute('INSERT INTO arrival VALUES(?,?,?,?,?,?,NULL)',(revision,now,endpoint,native,operation,bits))
    db.execute('INSERT INTO evidence VALUES(?,?,?,?,?)',
               (endpoint,native,revision,{'create':1,'update':2,'delete':4}[operation],
                json.dumps(fields,allow_nan=False,separators=(',',':'))))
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
        # Recovery shares the revision clock but creates no webhook rows.
        # Count actual arrivals so a large replay cannot evict recent evidence.
        db.execute('DELETE FROM arrival WHERE revision <= (SELECT revision FROM arrival '
                   'ORDER BY revision DESC LIMIT 1 OFFSET 50000)')
        db.execute('DELETE FROM arrival WHERE revision IN (SELECT revision FROM arrival WHERE stamp<? LIMIT 1000)',
                   (stamp-7*86400000,))
    print(json.dumps(dict(batch=len(rows),receipts=sum(r[6] for r in rows),
               oldest_ms=stamp-rows[0][3],elapsed_ms=round(1000*(time.monotonic()-start),2))),flush=True)
    return len(rows)


def remaining(path):
    with closing(sqlite3.connect(path,timeout=2)) as db:
        first=db.execute('SELECT min(first_at) FROM work').fetchone()[0]
    if first is None:
        return 0
    return max(0,min(WAIT,WAIT-(time.time_ns()//1000000-first)/1000))


async def worker(path,wake):
    while True:
        try:
            try:
                await asyncio.wait_for(wake.wait(),RECOVER)
            except TimeoutError:
                pass
            else:
                await asyncio.sleep(await asyncio.to_thread(remaining,path))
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
            # Keep WAL sidecars available for strictly read-only generation workers.
            # No transaction or cursor is retained, so checkpoints can still advance.
            task=asyncio.create_task(worker(path,wake))
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
    return lifespan
