"""Atomic local overlay and dependency work queues. No network, no app writes."""
from collections import Counter
from contextlib import closing
import json,time,sqlite3
from edges import TYPES,HOME,INDEX,MIRROR,signature,links
from projection import evaluate,ranked

def dump(v):
    return json.dumps(v,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)

def setup(db,source,index):
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA synchronous=FULL')
    db.execute('PRAGMA busy_timeout=2000')
    db.executescript('''
    CREATE TABLE IF NOT EXISTS observation(endpoint TEXT,native INTEGER,revision INTEGER,
        stamp INTEGER,checksum TEXT,blocked INTEGER,scope TEXT,data TEXT,
        PRIMARY KEY(endpoint,native));
    CREATE TABLE IF NOT EXISTS unresolved(endpoint TEXT,native INTEGER,reason TEXT,revision INTEGER,
        evidence TEXT,PRIMARY KEY(endpoint,native,reason));
    CREATE TABLE IF NOT EXISTS field_time(endpoint TEXT,native INTEGER,field TEXT,stamp INTEGER,
        PRIMARY KEY(endpoint,native,field));
    CREATE TABLE IF NOT EXISTS inbound(t INTEGER,k INTEGER,g INTEGER,PRIMARY KEY(t,k,g)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS fan(t INTEGER,k INTEGER,cursor INTEGER,revision INTEGER,
        PRIMARY KEY(t,k));
    CREATE TABLE IF NOT EXISTS impact(game INTEGER PRIMARY KEY,epoch INTEGER,first_at INTEGER);
    CREATE TABLE IF NOT EXISTS generation(epoch INTEGER);
    INSERT INTO generation SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM generation);
    CREATE TABLE IF NOT EXISTS evidence(endpoint TEXT,native INTEGER,revision INTEGER,op INTEGER,fields TEXT,
        PRIMARY KEY(endpoint,native,revision));
    CREATE TABLE IF NOT EXISTS former_name(native INTEGER,name TEXT,stamp INTEGER,
        PRIMARY KEY(native,name));
    CREATE TABLE IF NOT EXISTS impact_receipt(game INTEGER PRIMARY KEY,epoch INTEGER,obs_rev INTEGER,checked INTEGER);
    ''')
    db.execute('ATTACH ? as baseline',(source.as_uri()+'?mode=ro',))
    db.execute('ATTACH ? as rev',(index.as_uri()+'?mode=ro',))
    if db.execute('SELECT signature FROM rev.info').fetchone()!=(signature(source),):
        raise RuntimeError('baseline changed, rebuild reverse index')

def mark(db,games):
    if not games:
        return
    epoch=db.execute('UPDATE generation SET epoch=epoch+1 RETURNING epoch').fetchone()[0]
    clock=time.time_ns()//1000000
    db.executemany('INSERT INTO impact VALUES(?,?,?) ON CONFLICT(game) DO UPDATE SET epoch=excluded.epoch',
        ((g,epoch,clock) for g in games))

def next_row(db):
    return db.execute('''SELECT endpoint,native,revision,operations,facts FROM source_change
        ORDER BY first_at LIMIT 1''').fetchone()

def process(db,row,stats):
    endpoint,native,revision,op,facts=row
    key=row[:2]
    number=TYPES.index(endpoint)
    base=db.execute('SELECT facts FROM baseline.games WHERE id=?',(native,)).fetchone() if endpoint=='games' else None
    old=json.loads(base[0]) if base else {}
    saved=db.execute('SELECT data,stamp,checksum,blocked,revision FROM observation WHERE endpoint=? AND native=?',key).fetchone()
    prior=(json.loads(saved[0]),*saved[1:4]) if saved else None
    events=db.execute('''SELECT op,fields FROM evidence WHERE endpoint=? AND native=? AND revision<=?
        ORDER BY revision''',row[:3]).fetchall()
    if not events:
        events=[(op,facts)]
    observed=[(action,json.loads(data) if data else None) for action,data in events]
    value=evaluate(key,old,prior,observed)
    pending=value['reasons']
    targets=value['targets']
    prev_name=(prior[0].get('name') if prior else old.get('name')) if endpoint=='games' else None
    curr_name=value['data'].get('name') if endpoint=='games' else None
    # Baseline edges already live in the immutable reverse index.
    refs=set(links(value['data']))-set(links(old)) if endpoint=='games' else set()
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM source_change WHERE endpoint=? AND native=? AND revision=?',row[:3]).fetchone():
            stats['superseded']+=1
            return
        hinted={v[0] for v in db.execute('SELECT game FROM affected WHERE endpoint=? AND native=?',key)}
        if not saved or saved[-1]<revision:
            if (endpoint=='games' and isinstance(prev_name,str) and isinstance(curr_name,str)
                    and prev_name.strip() and curr_name.strip()
                    and prev_name.strip().casefold()!=curr_name.strip().casefold()):
                db.execute('INSERT OR IGNORE INTO former_name VALUES(?,?,?)',
                    (native,prev_name.strip(),value['stamp'] or int(time.time())))
            db.execute('INSERT OR REPLACE INTO observation VALUES(?,?,?,?,?,?,?,?)',
                (*key,revision,value['stamp'],value['checksum'],int(value['blocked']),value['scope'],dump(value['data'])))
            db.executemany('INSERT INTO field_time VALUES(?,?,?,?) ON CONFLICT(endpoint,native,field) DO UPDATE SET stamp=excluded.stamp WHERE excluded.stamp>field_time.stamp',
                ((*key,field,when) for field,when in value['observed'].items()))
            targets.update(hinted)
            if endpoint!='games':
                if not targets and not db.execute('SELECT 1 FROM rev.edge WHERE t=? AND k=? LIMIT 1',(number,native)).fetchone():
                    pending.add('unresolved_owner')
                db.executemany('INSERT OR IGNORE INTO inbound VALUES(?,?,?)',((number,native,g) for g in targets))
            elif value['changed']:
                db.executemany('INSERT OR IGNORE INTO inbound VALUES(?,?,?)',((TYPES.index(t),k,native) for t,k in refs))
            if endpoint=='games' and value['scope']!='unknown':
                db.execute("DELETE FROM unresolved WHERE endpoint='games' AND native=? AND reason='unknown_eligibility'",(native,))
            db.executemany('INSERT OR REPLACE INTO unresolved VALUES(?,?,?,?,?)',
                ((*key,reason,revision,'[]' if reason=='new_game_hold' else dump(observed)) for reason in pending))
            only_rank=(endpoint=='games' and value['changed']=={'similar_games'} and not value['blocked']
                and not (pending-{'omitted_fields'}) and ranked(value['data']['similar_games'],native))
            if only_rank:
                mark(db,{native})
            elif value['changed'] or pending or (saved and not saved[3] and value['blocked']):
                mark(db,targets)
                db.execute('INSERT OR REPLACE INTO fan VALUES(?,?,0,?)',(number,native,revision))
            stats['changed' if value['changed'] else 'unchanged']+=1
            stats[value['scope']]+=1
            stats['pending']+=bool(pending)
        else:
            stats['replay']+=1
        db.execute('DELETE FROM evidence WHERE endpoint=? AND native=? AND revision<=?',row[:3])
        db.execute('DELETE FROM source_change WHERE endpoint=? AND native=? AND revision=?',row[:3])

def expand(db):
    with db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT t,k,cursor,revision FROM fan ORDER BY rowid LIMIT 1').fetchone()
        if not row:
            return False
        t,k,cursor,revision=row
        ids=[r[0] for r in db.execute('''SELECT g FROM rev.edge WHERE t=? AND k=? AND g>?
            UNION SELECT g FROM inbound WHERE t=? AND k=? AND g>? ORDER BY g LIMIT 256''',(t,k,cursor)*2)]
        mark(db,ids)
        db.execute('DELETE FROM fan WHERE t=? AND k=?',(t,k))
        if len(ids)==256:
            db.execute('INSERT INTO fan VALUES(?,?,?,?)',(t,k,ids[-1],revision))
    return True

def run(db,limit=256):
    stats=Counter()
    for i in range(limit):
        row=next_row(db)
        if row:
            process(db,row,stats)
        more=expand(db)
        if not row and not more:
            break
        if i%16==15:
            time.sleep(.025)
    return dict(stats)

if __name__=='__main__':
    import fcntl
    start=time.monotonic()
    with (HOME/'local.lock').open('a') as lock,closing(sqlite3.connect((HOME/'receipts.db').as_uri()+'?mode=rw',uri=True)) as db:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        setup(db,MIRROR,INDEX)
        stats=run(db)
        print(dump(dict(stats=stats,seconds=round(time.monotonic()-start,3),
            remaining=db.execute('SELECT count(*) FROM source_change').fetchone()[0],
            fan=db.execute('SELECT count(*) FROM fan').fetchone()[0],
            impact=db.execute('SELECT count(*) FROM impact').fetchone()[0])))
