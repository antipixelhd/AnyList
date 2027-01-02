"""One-time reverse dependency index for immutable IGDB baseline."""
from contextlib import closing
from pathlib import Path
import sqlite3,json,time,os

MIRROR=Path('/var/lib/anylist-mirror/shared/igdb-capture.sqlite3')
HOME=Path('/var/lib/anylist-igdb-inbox')
INDEX=HOME/'baseline-links.db'
# Key positions are part of the index format.
TYPES='games covers artworks screenshots alternative_names game_localizations game_types game_statuses release_dates date_formats platforms platform_families genres themes age_ratings external_games external_game_sources websites involved_companies companies characters collections franchises'.split()
DIRECT={k:k for k in TYPES}
DIRECT.update(cover='covers',game_type='game_types',game_status='game_statuses',parent_game='games',version_parent='games')
CHILDREN='dlcs expansions standalone_expansions remakes remasters ports bundles similar_games'.split()
DIRECT.update(dict.fromkeys(CHILDREN,'games'))
NESTED={'involved_companies':('company','companies'),'platforms':('platform_family','platform_families'),
        'release_dates':('date_format','date_formats'),'external_games':('external_game_source','external_game_sources')}

def native(value):
    return value.get('id') if isinstance(value,dict) else value

def links(game):
    for field,value in game.items():
        typ=DIRECT.get(field)
        if typ is None:
            continue
        for item in value if isinstance(value,list) else [value]:
            key=native(item)
            if type(key) is int and 0<=key<2**63:
                yield typ,key
            if field in NESTED and isinstance(item,dict):
                col,other=NESTED[field]
                sub=native(item.get(col))
                if type(sub) is int and 0<=sub<2**63:
                    yield other,sub

def signature(path):
    stat=path.stat()
    return json.dumps([stat.st_size,stat.st_mtime_ns,TYPES])

def build(source,target):
    stamp=signature(source)
    scratch=target.with_suffix('.building')
    start=time.monotonic()
    with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(scratch)) as db:
        db.executescript('''PRAGMA cache_size=-48000; PRAGMA temp_store=FILE;
        PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
        DROP TABLE IF EXISTS edge; DROP TABLE IF EXISTS raw; DROP TABLE IF EXISTS info;
        CREATE TABLE raw(t INTEGER,k INTEGER,g INTEGER);
        CREATE TABLE edge(t INTEGER,k INTEGER,g INTEGER,PRIMARY KEY(t,k,g)) WITHOUT ROWID;
        CREATE TABLE info(signature TEXT);''')
        numbers={v:i for i,v in enumerate(TYPES)}
        count=0
        with db:
            for gid,facts in src.execute('SELECT id,facts FROM games'):
                obj=json.loads(facts)
                if obj.get('id')!=gid:
                    raise ValueError('baseline identity')
                db.executemany('INSERT INTO raw VALUES(?,?,?)',((numbers[e],k,gid) for e,k in set(links(obj))))
                count+=1
                if count%5000==0:
                    time.sleep(.05)
            db.execute('INSERT INTO edge SELECT * FROM raw ORDER BY 1,2,3')
            db.execute('DROP TABLE raw')
            db.execute('INSERT INTO info VALUES(?)',(stamp,))
        if not count or stamp!=signature(source):
            raise ValueError('baseline changed')
        db.execute('VACUUM')
        edges=db.execute('SELECT count(*) FROM edge').fetchone()[0]
        if db.execute('pragma quick_check').fetchone()!=('ok',):
            raise RuntimeError('index check failed')
    with scratch.open('rb') as f:
        os.fsync(f.fileno())
    scratch.replace(target)
    print(json.dumps(dict(games=count,edges=edges,seconds=round(time.monotonic()-start,2),bytes=target.stat().st_size)))

if __name__=='__main__':
    build(MIRROR,INDEX)
