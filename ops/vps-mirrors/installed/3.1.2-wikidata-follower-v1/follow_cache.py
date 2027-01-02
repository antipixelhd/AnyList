import ipaddress
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent
REPORT = ROOT.parent/'progress-web-v1'/'worker-status'/'wikidata.json'
PROPERTIES = ('P345','P5794','P9043','P1733')
MAX_ROWS = 10000
GENERATION_SQL = '''
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '4s';
WITH picked AS MATERIALIZED (
 SELECT id,observed_at,published_at,coverage,active
 FROM game_mapping_generations WHERE source='wikidata' AND published_at IS NOT NULL
 AND coverage->>'scope'='retrieved_game_evidence'
 ORDER BY published_at DESC,id DESC LIMIT 2
)
SELECT jsonb_build_object('kind','header','id',id,'observed',observed_at,'published',published_at,
                         'rows',coverage->'rows','complete',coverage->'complete','active',active)
FROM picked ORDER BY published_at,id;
WITH picked AS MATERIALIZED (
 SELECT id,observed_at,coverage
 FROM game_mapping_generations WHERE source='wikidata' AND published_at IS NOT NULL
 AND coverage->>'scope'='retrieved_game_evidence'
 ORDER BY published_at DESC,id DESC LIMIT 2
)
SELECT jsonb_build_object('kind','row','generation',p.id,'qid',r.native,'revision',r.data->'value'->'lastrevid','label',r.title,
   'lookup_fresh',coalesce((r.data->>'observed_at')::timestamp,p.observed_at) >=
       (now() AT TIME ZONE 'utc') - interval '2 days',
   'claims',jsonb_build_object('P345',r.data->'value'->'claims'->'P345',
                             'P5794',r.data->'value'->'claims'->'P5794',
                             'P9043',r.data->'value'->'claims'->'P9043',
                             'P1733',r.data->'value'->'claims'->'P1733'))
FROM picked p JOIN game_mapping_references r ON r.generation=p.id
WHERE jsonb_typeof(p.coverage->'rows')='number' AND (p.coverage->>'rows')::int BETWEEN 1 AND 10000
ORDER BY p.id,r.native;
ROLLBACK;
'''
SCHEMA = '''
CREATE TABLE IF NOT EXISTS checkpoint(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), published TEXT NOT NULL, generation TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS item(
    qid TEXT PRIMARY KEY, source_revision INTEGER NOT NULL, facts TEXT NOT NULL, observed TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending(
    qid TEXT PRIMARY KEY, source_revision INTEGER NOT NULL, before_facts TEXT, after_facts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS publication_receipt(
    qid TEXT PRIMARY KEY, source_revision INTEGER NOT NULL, generation TEXT NOT NULL,
    verified_at TEXT NOT NULL
);
'''


def encode(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def utc_instant(value):
    parsed=datetime.fromisoformat(value)
    if parsed.utcoffset() is None:parsed=parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec='microseconds')


def project(row):
    qid, revision, label, claims=(row[k] for k in ('qid','revision','label','claims'))
    if not isinstance(qid,str) or not re.fullmatch(r'Q[1-9][0-9]*',qid):
        raise ValueError('Unverified entity ID')
    if type(revision) is not int or revision<=0 or not isinstance(label,str) or not label.strip():
        raise ValueError('Unavailable source revision or label')
    if set(claims)!=set(PROPERTIES) or any(
        body is not None and (not isinstance(body,list) or any(not isinstance(item,dict) for item in body))
        for body in claims.values()
    ):
        raise ValueError('Unexpected claim coverage')
    facts={'label':label,'claims':{name:sorted(body or [],key=encode) for name,body in claims.items()}}
    return qid,revision,encode(facts)


def read_cache(dsn):
    url=urlsplit(dsn)
    host=url.hostname
    if not host or (host!='localhost' and not ipaddress.ip_address(host).is_loopback):
        raise ValueError('Preview database must be on loopback')
    dbname=unquote(url.path.lstrip('/'))
    if not re.fullmatch(r'[A-Za-z0-9_]*beta[A-Za-z0-9_]*',dbname):
        raise ValueError('Unexpected database target')
    env={'PATH':'/usr/bin:/bin','PGHOST':host,'PGPORT':str(url.port or 5432),'PGDATABASE':dbname,
        'PGUSER':unquote(url.username or ''),'PGPASSWORD':unquote(url.password or ''),
        'PGOPTIONS':'-c default_transaction_read_only=on','PGCONNECT_TIMEOUT':'5'}
    p=subprocess.run(['/usr/bin/psql','-X','-v','ON_ERROR_STOP=1','-Aqt','-c',GENERATION_SQL],
                     env=env,capture_output=True,timeout=12,check=True)
    records=[json.loads(line) for line in p.stdout.splitlines() if line.startswith(b'{')]
    headers={row['id']:row for row in records if row['kind']=='header'}
    if not headers:
        raise ValueError('No published scoped cache')
    generations={}
    fresh={}
    for key,header in headers.items():
        limit=header['rows']
        if header['complete'] is not True or type(limit) is not int or not 1<=limit<=MAX_ROWS:
            raise ValueError('Incomplete scoped cache')
        generations[key]=(utc_instant(header['published']),utc_instant(header['observed']),limit,{})
    for row in records:
        if row['kind']!='row':
            continue
        scope=generations[row['generation']][3]
        qid,revision,facts=project(row)
        if qid in scope:raise ValueError('Duplicate cache record')
        scope[qid]=(revision,facts)
        if row['lookup_fresh'] is True:
            fresh.setdefault(row['generation'],{})[qid]=(revision,facts)
    active=[key for key,header in headers.items() if header['active'] is True]
    if len(active)>1:
        raise ValueError('Ambiguous active scoped generation')
    proof=(active[0],fresh.get(active[0],{})) if active else None
    return [(key,*value) for key,value in generations.items()],proof


def capture(path,generations, *, proof=None):
    if not generations:
        raise ValueError('No evidence to capture')
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA synchronous=FULL')
        db.executescript(SCHEMA)
        db.execute('BEGIN IMMEDIATE')
        saved=db.execute('SELECT published,generation FROM checkpoint WHERE singleton=1').fetchone()
        changed=0
        for key,published,observed,expected,items in sorted(generations,key=lambda x:(x[1],x[0])):
            if not 1<=expected<=MAX_ROWS or len(items)!=expected:
                raise ValueError('Incomplete scoped generation')
            if saved is not None and (published,key)<=saved:
                continue
            for qid,(revision,facts) in items.items():
                previous=db.execute('SELECT source_revision,facts FROM item WHERE qid=?',(qid,)).fetchone()
                if previous and revision<previous[0]:
                    continue
                if previous and revision==previous[0] and facts!=previous[1]:
                    raise ValueError('Conflicting facts at the same provider revision')
                db.execute('''INSERT INTO item VALUES (?,?,?,?)
                    ON CONFLICT(qid) DO UPDATE SET source_revision=excluded.source_revision,
                      facts=excluded.facts,observed=excluded.observed''',(qid,revision,facts,observed))
                if not previous or previous[1]!=facts:
                    db.execute('''INSERT INTO pending VALUES (?,?,?,?)
                        ON CONFLICT(qid) DO UPDATE SET source_revision=excluded.source_revision,
                        after_facts=excluded.after_facts''',(qid,revision,previous[1] if previous else None,facts))
                    changed+=1
            # This cache may evict IDs. Omission never withdraws retained evidence.
            db.execute('''INSERT INTO checkpoint VALUES (1,?,?) ON CONFLICT(singleton) DO UPDATE SET
                published=excluded.published,generation=excluded.generation''',(published,key))
            saved=(published,key)
        staged=db.execute('SELECT count(*) FROM item').fetchone()[0]
        result=dict(staged=staged,changed=changed)
        if proof is not None:
            generation,available=proof
            checked=datetime.now(timezone.utc).isoformat()
            current={}
            for qid,revision,facts in db.execute('SELECT qid,source_revision,facts FROM item'):
                confirmed=available.get(qid)
                if confirmed and confirmed[0]>=revision and confirmed[1]==facts:
                    current[qid]=confirmed
            receipts=[]
            for qid,revision,facts in db.execute('SELECT qid,source_revision,after_facts FROM pending'):
                confirmed=current.get(qid)
                if confirmed and confirmed[0]>=revision and confirmed[1]==facts:
                    receipts.append((qid,confirmed[0],generation,checked))
            db.executemany('''INSERT INTO publication_receipt VALUES (?,?,?,?)
                ON CONFLICT(qid) DO UPDATE SET source_revision=excluded.source_revision,
                  generation=excluded.generation,verified_at=excluded.verified_at''',receipts)
            db.executemany('DELETE FROM pending WHERE qid=?',[(row[0],) for row in receipts])
            result.update(available=len(current),acknowledged=len(receipts))
        result['pending']=db.execute('SELECT count(*) FROM pending').fetchone()[0]
    return result


def report(phase, **data):
    body=encode(dict(phase=phase,updated_at=datetime.now(timezone.utc).isoformat(),**data))
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=REPORT.parent,delete=False) as out:
        out.write(body+'\n')
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name,REPORT)


def main():
    try:
        scopes,proof=read_cache(os.environ['DATABASE_URL'])
        status=capture(ROOT/'observations.sqlite3',scopes,proof=proof)
        report('staged',staged=status['staged'],pending=status['pending'],available=status.get('available',0),
            reason='cache_follower')
        print(encode(status))
    except (OSError,ValueError,TypeError,KeyError,subprocess.SubprocessError,sqlite3.Error) as failure:
        report('failed',reason='validation')
        print('Scoped local capture failed: '+type(failure).__name__)
        raise SystemExit(1) from None

if __name__=='__main__':
    main()
